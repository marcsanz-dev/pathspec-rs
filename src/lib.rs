//! Rust core of `pathspec-rs`.
//!
//! Takes the regular expressions that pathspec generates (already translated to
//! the syntax of the `regex` crate) and answers the same as pathspec's "simple"
//! backends:
//!
//! - `PathSpec` mode: the last pattern that matches (highest index) wins.
//! - `GitIgnoreSpec` mode: it also matters whether the match came from a
//!   directory pattern (group `ps_d`), with the same priorities as
//!   `SimpleGiBackend.match_file()`.
//!
//! Lists of paths are handled in a single call and, above a certain size, by
//! several threads without the GIL.

mod fast;
mod pool;
mod stat;
mod walk;

use std::borrow::Cow;
use std::sync::OnceLock;
use std::sync::atomic::{AtomicUsize, Ordering};

use pyo3::exceptions::PyValueError;
use pyo3::ffi;
use pyo3::intern;
use pyo3::prelude::*;
use pyo3::types::{PyBool, PyBytes, PyInt, PyList, PyString, PyType};
use rayon::prelude::*;
use regex::bytes::{Regex, RegexBuilder, RegexSet, RegexSetBuilder};

use crate::pool::SharedPool;

/// Size limit of the compiled regex programs.
const SIZE_LIMIT: usize = 256 << 20;
/// Memory for the lazy DFA. The default is too small for hundreds of patterns,
/// and the engine then falls back to a much slower mode (4.5 s instead of 0.11 s
/// in one measurement).
const DFA_SIZE_LIMIT: usize = 128 << 20;
/// The group pathspec uses to mark directory matches.
const DIR_GROUP: &str = "(?P<ps_d>";

/// From how many paths a list is split among several threads.
static PARALLEL_MIN: AtomicUsize = AtomicUsize::new(16_384);

static POOL: SharedPool = SharedPool::new();

/// Result codes, one per path.
const CODE_NONE: u8 = 0; // no pattern matches: include = None
const CODE_INCLUDE: u8 = 1; // include = True
const CODE_EXCLUDE: u8 = 2; // include = False
const CODE_FALLBACK: u8 = 3; // not a plain str, or not valid UTF-8: left to Python

#[pyclass(frozen, module = "pathspec_rs._pathspec_rs")]
struct Matcher {
    set: RegexSet,
    sources: Vec<String>,
    /// One regex per pattern, compiled only when its `ps_d` group has to be read.
    singles: Vec<OnceLock<Regex>>,
    has_dir_group: Vec<bool>,
    /// Index of each pattern in `spec.patterns`.
    indices: Vec<usize>,
    includes: Vec<bool>,
    gitignore: bool,
}

fn build_single(src: &str) -> Result<Regex, regex::Error> {
    RegexBuilder::new(src).size_limit(SIZE_LIMIT).dfa_size_limit(DFA_SIZE_LIMIT).build()
}

impl Matcher {
    /// Did pattern `si` capture the directory group?
    /// Same as `bool(match.groupdict().get('ps_d'))` in Python.
    fn dir_mark(&self, si: usize, path: &str) -> bool {
        if !self.has_dir_group[si] {
            return false;
        }
        let re = self.singles[si].get_or_init(|| {
            build_single(&self.sources[si]).expect("it already compiled as part of the set")
        });
        match re.captures(path.as_bytes()) {
            Some(caps) => caps.name("ps_d").is_some_and(|m| !m.is_empty()),
            None => false,
        }
    }

    fn check(&self, path: &str) -> (Option<bool>, Option<usize>) {
        let matches = self.set.matches(path.as_bytes());
        if !matches.matched_any() {
            return (None, None);
        }
        if !self.gitignore {
            let si = matches.iter().next_back().expect("matched_any");
            return (Some(self.includes[si]), Some(self.indices[si]));
        }
        // A literal copy of SimpleGiBackend.match_file(), which goes through the
        // patterns in reverse order.
        let mut out: (Option<bool>, Option<usize>) = (None, None);
        let mut out_priority = 0u8;
        for si in matches.iter().rev() {
            let priority = if self.dir_mark(si, path) { 1 } else { 2 };
            if priority > out_priority {
                out = (Some(self.includes[si]), Some(self.indices[si]));
                out_priority = priority;
            }
            if priority == 2 {
                break;
            }
        }
        out
    }

    fn code(&self, path: Option<&str>) -> (u8, i64) {
        match path {
            None => (CODE_FALLBACK, -1),
            Some(p) => match self.check(p) {
                (None, _) => (CODE_NONE, -1),
                (Some(true), Some(i)) => (CODE_INCLUDE, i as i64),
                (Some(false), Some(i)) => (CODE_EXCLUDE, i as i64),
                (Some(_), None) => unreachable!(),
            },
        }
    }

    /// Normalizes and checks every path: `(code, index)` for each one.
    fn batch(&self, py: Python<'_>, paths: &Bound<'_, PyList>, seps: &[String]) -> Vec<(u8, i64)> {
        if paths.len() < PARALLEL_MIN.load(Ordering::Relaxed) {
            // Short list: no copies, no threads.
            return paths
                .iter()
                .map(|item| match exact_str(&item) {
                    Some(s) => self.code(Some(&normalize(s, seps))),
                    None => self.code(None),
                })
                .collect();
        }
        // Long list: copy the (normalized) paths, so that the GIL can be released
        // and the work shared among threads.
        let owned: Vec<Option<String>> = paths
            .iter()
            .map(|item| exact_str(&item).map(|s| normalize(s, seps).into_owned()))
            .collect();
        let check = |p: &Option<String>| self.code(p.as_deref());
        py.detach(|| match POOL.get(0) {
            Some(pool) => pool.install(|| owned.par_iter().map(check).collect()),
            None => owned.iter().map(check).collect(),
        })
    }
}

/// Same as `pathspec.util.normalize_file()` for a `str`.
fn normalize<'a>(path: &'a str, seps: &[String]) -> Cow<'a, str> {
    let mut cur: Cow<'a, str> = Cow::Borrowed(path);
    for sep in seps {
        if cur.contains(sep.as_str()) {
            cur = Cow::Owned(cur.replace(sep.as_str(), "/"));
        }
    }
    let skip = if cur.starts_with('/') {
        1
    } else if cur.starts_with("./") {
        2
    } else {
        0
    };
    if skip == 0 {
        cur
    } else {
        match cur {
            Cow::Borrowed(s) => Cow::Borrowed(&s[skip..]),
            Cow::Owned(s) => Cow::Owned(s[skip..].to_owned()),
        }
    }
}

/// The text of an exact `str` (not a subclass), or `None`.
fn exact_str<'a>(item: &'a Bound<'_, PyAny>) -> Option<&'a str> {
    let s = item.cast_exact::<PyString>().ok()?;
    s.to_str().ok()
}

/// Creates an object of a Python class with these attributes, without calling its
/// `__init__`.
fn new_object<'py, const N: usize>(
    cls: &Bound<'py, PyType>,
    names: &[Bound<'py, PyString>; N],
    values: [&Bound<'py, PyAny>; N],
) -> PyResult<Bound<'py, PyAny>> {
    let py = cls.py();
    // SAFETY: `cls` is a live type and the GIL is held. PyType_GenericAlloc returns
    // a new reference (or NULL with an exception set), and PyObject_GenericSetAttr
    // is `object.__setattr__`.
    let obj = unsafe {
        Bound::from_owned_ptr_or_err(py, ffi::PyType_GenericAlloc(cls.as_type_ptr(), 0))?
    };
    for (name, value) in names.iter().zip(values) {
        let rc =
            unsafe { ffi::PyObject_GenericSetAttr(obj.as_ptr(), name.as_ptr(), value.as_ptr()) };
        if rc != 0 {
            return Err(PyErr::fetch(py));
        }
    }
    Ok(obj)
}

/// Creates `pathspec.util.CheckResult` objects without running Python code.
///
/// It is a frozen dataclass, so its `__init__` makes three calls to
/// `object.__setattr__`. This does the same through the C API.
struct ResultFactory<'py> {
    cls: Bound<'py, PyType>,
    names: [Bound<'py, PyString>; 3],
    none: Bound<'py, PyAny>,
    include: Bound<'py, PyAny>,
    exclude: Bound<'py, PyAny>,
    /// The pattern indexes as Python integers.
    ints: Vec<Bound<'py, PyInt>>,
}

impl<'py> ResultFactory<'py> {
    fn new(py: Python<'py>, cls: &Bound<'py, PyType>, matcher: &Matcher) -> Self {
        let max = matcher.indices.iter().max().map_or(0, |m| m + 1);
        ResultFactory {
            cls: cls.clone(),
            names: [
                intern!(py, "file").clone(),
                intern!(py, "include").clone(),
                intern!(py, "index").clone(),
            ],
            none: py.None().into_bound(py),
            include: PyBool::new(py, true).to_owned().into_any(),
            exclude: PyBool::new(py, false).to_owned().into_any(),
            ints: (0..max).map(|i| PyInt::new(py, i)).collect(),
        }
    }

    /// `code` must not be `CODE_FALLBACK`.
    fn create(
        &self,
        file: &Bound<'py, PyAny>,
        code: u8,
        index: i64,
    ) -> PyResult<Bound<'py, PyAny>> {
        let (include, index) = match code {
            CODE_INCLUDE => (&self.include, self.ints[index as usize].as_any()),
            CODE_EXCLUDE => (&self.exclude, self.ints[index as usize].as_any()),
            _ => (&self.none, &self.none),
        };
        new_object(&self.cls, &self.names, [file, include, index])
    }
}

#[pymethods]
impl Matcher {
    #[new]
    fn new(
        regexes: Vec<String>,
        indices: Vec<usize>,
        includes: Vec<bool>,
        gitignore: bool,
    ) -> PyResult<Self> {
        if regexes.len() != indices.len() || regexes.len() != includes.len() {
            return Err(PyValueError::new_err(
                "regexes, indices and includes must have the same length",
            ));
        }
        let set = RegexSetBuilder::new(&regexes)
            .size_limit(SIZE_LIMIT)
            .dfa_size_limit(DFA_SIZE_LIMIT)
            .build()
            .map_err(|e| PyValueError::new_err(e.to_string()))?;
        let has_dir_group = regexes.iter().map(|r| gitignore && r.contains(DIR_GROUP)).collect();
        // Individual regexes are compiled on demand: with 300 patterns, compiling
        // all of them here took about 50 ms. They cannot fail later, because the
        // set that contains them compiled with these same limits.
        let singles = (0..regexes.len()).map(|_| OnceLock::new()).collect();
        Ok(Matcher { set, sources: regexes, singles, has_dir_group, indices, includes, gitignore })
    }

    /// Same as `_Backend.match_file()`: returns `(include, index)`.
    fn match_file(&self, path: &str) -> (Option<bool>, Option<usize>) {
        self.check(path)
    }

    /// Normalizes and checks a whole list of paths.
    ///
    /// Returns `(codes, indices)`: `codes` is a `bytes` with one code per path
    /// (see CODE_*) and `indices` the list of pattern indexes (-1 for none), if
    /// `want_index` is true.
    #[pyo3(signature = (paths, seps, want_index = false))]
    fn match_batch<'py>(
        &self,
        py: Python<'py>,
        paths: &Bound<'py, PyList>,
        seps: Vec<String>,
        want_index: bool,
    ) -> (Bound<'py, PyBytes>, Option<Vec<i64>>) {
        let results = self.batch(py, paths, &seps);
        let codes: Vec<u8> = results.iter().map(|r| r.0).collect();
        let idx = want_index.then(|| results.iter().map(|r| r.1).collect());
        (PyBytes::new(py, &codes), idx)
    }

    /// Like `match_batch`, but returns the list of `CheckResult` directly.
    ///
    /// Positions that Rust cannot answer are left as `None`, and listed in the
    /// second value for Python to fill in.
    fn check_batch<'py>(
        &self,
        py: Python<'py>,
        paths: &Bound<'py, PyList>,
        seps: Vec<String>,
        cls: &Bound<'py, PyType>,
    ) -> PyResult<(Bound<'py, PyList>, Vec<usize>)> {
        let results = self.batch(py, paths, &seps);
        let factory = ResultFactory::new(py, cls, self);
        let mut pending = Vec::new();
        let mut out: Vec<Bound<'py, PyAny>> = Vec::with_capacity(results.len());
        for (pos, (item, &(code, index))) in paths.iter().zip(&results).enumerate() {
            if code == CODE_FALLBACK {
                pending.push(pos);
                out.push(py.None().into_bound(py));
            } else {
                out.push(factory.create(&item, code, index)?);
            }
        }
        Ok((PyList::new(py, out)?, pending))
    }

    fn __len__(&self) -> usize {
        self.sources.len()
    }
}

/// Sets from how many paths a list is split among threads. Useful to measure:
/// 0 = always, a huge number = never.
#[pyfunction]
fn set_parallel_min(n: usize) {
    PARALLEL_MIN.store(n, Ordering::Relaxed);
}

#[pyfunction]
fn get_parallel_min() -> usize {
    PARALLEL_MIN.load(Ordering::Relaxed)
}

/// Translates a regex generated by pathspec, or returns `None` if it is not one
/// of the known forms (see `fast.rs`).
#[pyfunction]
fn fast_translate(regex: &str) -> Option<String> {
    fast::translate(regex)
}

#[pymodule]
fn _pathspec_rs(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_class::<Matcher>()?;
    m.add_class::<walk::Walker>()?;
    m.add_function(wrap_pyfunction!(fast_translate, m)?)?;
    m.add_function(wrap_pyfunction!(set_parallel_min, m)?)?;
    m.add_function(wrap_pyfunction!(get_parallel_min, m)?)?;
    m.add_function(wrap_pyfunction!(stat::directory_stats, m)?)?;
    m.add_function(wrap_pyfunction!(walk::set_walk_threads, m)?)?;
    m.add_function(wrap_pyfunction!(walk::get_walk_threads, m)?)?;
    m.add("CODE_FALLBACK", CODE_FALLBACK)?;
    Ok(())
}
