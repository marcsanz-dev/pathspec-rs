//! Directory walking for `match_tree_files()`, `check_tree_files()` and
//! `match_tree_entries()`.
//!
//! Produces exactly the files that `pathspec.util.iter_tree_files()` yields (or the
//! files and directories of `iter_tree_entries()`), in the same order, but reads several directories ahead in parallel and matches
//! each file where it is found, so a path that is not going to be returned never
//! becomes a Python object.
//!
//! Only plain directories and regular files are handled here. Anything that
//! needs a decision (symbolic links, junctions, names that are not valid
//! Unicode, directories that cannot be read...) is handed back to Python as a
//! [`Special`], in its place in the sequence, and is resolved there by pathspec's
//! own rules.
//!
//! pathspec resolves the real path of every directory to detect link cycles,
//! which is most of what a walk costs. A plain directory inside a plain
//! directory cannot form a cycle, so here that check is only made below a
//! followed link (when `ancestors` is not empty).

use std::ffi::OsString;
use std::fs::Metadata;
use std::path::{MAIN_SEPARATOR, MAIN_SEPARATOR_STR, PathBuf};

use std::sync::OnceLock;
use std::sync::atomic::{AtomicUsize, Ordering};

use pyo3::intern;
use pyo3::prelude::*;
use pyo3::types::{PyList, PyString, PyType};
use rayon::prelude::*;

use crate::pool::SharedPool;
use crate::stat::stat_result;
use crate::{CODE_INCLUDE, Matcher, ResultFactory, new_object};

/// How many directories may be read ahead at once. Starts at 1 and doubles, so
/// that taking only the first results does not scan the whole tree.
const MAX_READ_AHEAD: usize = 256;
/// Threads that read directories; 0 = automatic.
static WALK_THREADS: AtomicUsize = AtomicUsize::new(0);
/// Automatic: as many as processors, up to this number. The gain from 4 to 8 threads
/// is already smaller than from 2 to 4.
const MAX_AUTO_THREADS: usize = 8;

/// Sets how many threads read directories. 1 = no extra threads, 0 = automatic.
#[pyfunction]
pub fn set_walk_threads(n: usize) {
    WALK_THREADS.store(n, Ordering::Relaxed);
}

/// How many threads read directories (the actual number, also if it is automatic).
#[pyfunction]
pub fn get_walk_threads() -> usize {
    static AUTO: OnceLock<usize> = OnceLock::new();
    match WALK_THREADS.load(Ordering::Relaxed) {
        0 => *AUTO.get_or_init(|| {
            std::thread::available_parallelism().map_or(1, |n| n.get()).min(MAX_AUTO_THREADS)
        }),
        n => n,
    }
}

static POOL: SharedPool = SharedPool::new();

/// Windows only opens longer directory paths if the machine is configured for
/// it, and Python and Rust deal with that differently. Leave those to Python.
const WINDOWS_LONG_PATH: usize = 240;

/// Which files to return.
#[derive(Clone, Copy, PartialEq)]
enum Mode {
    Match,
    Negate,
    Check,
}

/// A result.
struct Hit {
    /// Relative to the root, with '/'.
    path: String,
    code: u8,
    /// Index of the pattern.
    index: i64,
    /// Only when walking entries.
    metadata: Option<Box<Metadata>>,
}

/// Something Python has to resolve.
enum Special {
    /// Entry `name` of directory `dir`: a link, a junction, an odd name...
    Entry { dir: String, name: OsString },
    /// A directory that has to be walked entirely by pathspec's own code.
    Directory { dir: String },
    /// The directory is one of its own ancestors: (real path, first, second).
    Cycle { real: String, first: String, dir: String },
}

enum Node {
    Files(Vec<Hit>),
    Dir(String),
    Special(Special),
}

#[pyclass(module = "pathspec_rs._pathspec_rs")]
pub struct Walker {
    matcher: Py<Matcher>,
    root: PathBuf,
    mode: Mode,
    /// Return `TreeEntry` objects, also for directories.
    entries: bool,
    /// Directory where this walk starts, relative to the root.
    start: String,
    /// Real path of `start`.
    real_start: String,
    /// Real path and relative path of every directory above a followed link.
    ancestors: Vec<(String, String)>,
    /// Pending nodes; the next one is the last.
    stack: Vec<Node>,
    read_ahead: usize,
}

fn join(dir: &str, name: &str) -> String {
    if dir.is_empty() { name.to_owned() } else { format!("{dir}/{name}") }
}

/// From '/' to the separator of the platform, as `os.path.join()` would write it.
fn native(path: &str) -> std::borrow::Cow<'_, str> {
    if MAIN_SEPARATOR == '/' || !path.contains('/') {
        path.into()
    } else {
        path.replace('/', MAIN_SEPARATOR_STR).into()
    }
}

#[cfg(windows)]
fn is_reparse_point(entry: &std::fs::DirEntry) -> std::io::Result<bool> {
    use std::os::windows::fs::MetadataExt;
    const FILE_ATTRIBUTE_REPARSE_POINT: u32 = 0x400;
    // On Windows this comes with the directory listing: it is not a system call.
    Ok(entry.metadata()?.file_attributes() & FILE_ATTRIBUTE_REPARSE_POINT != 0)
}

#[cfg(not(windows))]
fn is_reparse_point(_: &std::fs::DirEntry) -> std::io::Result<bool> {
    Ok(false)
}

/// Takes the accumulated files as a node, if there are any.
fn take(files: &mut Vec<Hit>) -> Option<Node> {
    (!files.is_empty()).then(|| Node::Files(std::mem::take(files)))
}

impl Walker {
    /// If `dir` is really one of the directories above it, returns the cycle.
    fn cycle(&self, dir: &str) -> Option<Special> {
        if self.ancestors.is_empty() {
            return None;
        }
        let below = dir[self.start.len()..].trim_start_matches('/');
        let mut real = PathBuf::from(&self.real_start);
        if !below.is_empty() {
            real.push(&*native(below));
        }
        let real = real.to_str()?;
        let (_, first) = self.ancestors.iter().find(|(r, _)| r == real)?;
        Some(Special::Cycle { real: real.to_owned(), first: first.clone(), dir: dir.to_owned() })
    }

    /// Reads one directory. The order is the one given by the system, which is
    /// also the one of `os.scandir()`.
    fn scan(&self, matcher: &Matcher, dir: &str) -> Vec<Node> {
        if let Some(cycle) = self.cycle(dir) {
            return vec![Node::Special(cycle)];
        }
        let by_python = || vec![Node::Special(Special::Directory { dir: dir.to_owned() })];
        let mut full = self.root.clone();
        full.push(&*native(dir));
        if cfg!(windows) && full.as_os_str().len() >= WINDOWS_LONG_PATH {
            return by_python();
        }
        // On any error Python repeats the read, so that the exception is its own.
        let Ok(entries) = std::fs::read_dir(&full) else {
            return by_python();
        };

        let mut nodes = Vec::new();
        let mut files: Vec<Hit> = Vec::new();
        for entry in entries {
            let Ok(entry) = entry else {
                return by_python();
            };
            let name = entry.file_name();
            let special = |name| Node::Special(Special::Entry { dir: dir.to_owned(), name });
            let mut node = None;
            match (name.to_str(), entry.file_type(), is_reparse_point(&entry)) {
                (Some(name), Ok(kind), Ok(false)) if !kind.is_symlink() => {
                    let path = join(dir, name);
                    // pathspec reads the metadata of everything, and reports the errors.
                    let metadata = match self.entries.then(|| entry.metadata()).transpose() {
                        Ok(metadata) => metadata.map(Box::new),
                        Err(_) => {
                            nodes.extend(take(&mut files));
                            nodes.push(special(name.into()));
                            continue;
                        }
                    };
                    if kind.is_dir() && !self.entries {
                        nodes.extend(take(&mut files));
                        nodes.push(Node::Dir(path));
                        continue;
                    }
                    if kind.is_dir() {
                        node = Some(Node::Dir(path.clone()));
                    }
                    // Sockets, devices...: pathspec does not return them.
                    if kind.is_file() || kind.is_dir() {
                        let (code, index) = matcher.code(Some(&path));
                        let wanted = match self.mode {
                            Mode::Match => code == CODE_INCLUDE,
                            Mode::Negate => code != CODE_INCLUDE,
                            Mode::Check => true,
                        };
                        if wanted {
                            files.push(Hit { path, code, index, metadata });
                        }
                    }
                }
                _ => node = Some(special(name)),
            }
            if let Some(node) = node {
                nodes.extend(take(&mut files));
                nodes.push(node);
            }
        }
        nodes.extend(take(&mut files));
        nodes
    }

    /// Reads the next directories in order and puts their contents in place.
    fn expand(&mut self) {
        let mut nodes_to_read = 0;
        let mut from = self.stack.len();
        while from > 0 && nodes_to_read < self.read_ahead {
            from -= 1;
            if matches!(self.stack[from], Node::Dir(_)) {
                nodes_to_read += 1;
            }
        }
        // Threads are not needed to read only one directory. The pool is requested
        // every time because the process may have been forked since the last one.
        let pool = match get_walk_threads() {
            threads if threads > 1 && nodes_to_read > 1 => POOL.get(threads),
            _ => None,
        };
        let nodes = self.stack.split_off(from);
        let matcher = self.matcher.get();
        let this = &*self;
        let read = |node| match node {
            Node::Dir(dir) => this.scan(matcher, &dir),
            other => vec![other],
        };
        let lists: Vec<Vec<Node>> = match &pool {
            None => nodes.into_iter().map(read).collect(),
            Some(pool) => pool.install(|| nodes.into_par_iter().map(read).collect()),
        };
        for list in lists {
            self.stack.extend(list.into_iter().rev());
        }
        self.read_ahead = (self.read_ahead * 2).min(MAX_READ_AHEAD);
    }
}

#[pymethods]
impl Walker {
    /// `mode`: 0 = matching files, 1 = files that do not match, 2 = check all files,
    /// 3 = matching entries, 4 = entries that do not match.
    #[new]
    fn new(
        matcher: Py<Matcher>,
        root: PathBuf,
        mode: u8,
        start: &str,
        real_start: String,
        ancestors: Vec<(String, String)>,
    ) -> Self {
        let start = start.replace(MAIN_SEPARATOR, "/");
        Walker {
            matcher,
            root,
            mode: match mode {
                0 | 3 => Mode::Match,
                1 | 4 => Mode::Negate,
                _ => Mode::Check,
            },
            entries: mode >= 3,
            stack: vec![Node::Dir(start.clone())],
            start,
            real_start,
            ancestors,
            read_ahead: 1,
        }
    }

    /// Returns `(files, special)` or `None` at the end of the walk.
    ///
    /// `files` are the next results: paths, or instances of `result_type`, which must
    /// be `CheckResult` when checking and `TreeEntry` when walking entries. `special` is what comes right after them, if Python has to
    /// resolve it: `("entry", dir, name)`, `("directory", dir)` or
    /// `("cycle", real, first, second)`.
    #[allow(clippy::type_complexity)]
    fn next_batch<'py>(
        &mut self,
        py: Python<'py>,
        result_type: &Bound<'py, PyType>,
    ) -> PyResult<Option<(Bound<'py, PyList>, Option<Bound<'py, PyAny>>)>> {
        let mut hits: Vec<Hit> = Vec::new();
        let mut special = None;
        while hits.is_empty() && special.is_none() {
            match self.stack.last() {
                None => return Ok(None),
                Some(Node::Dir(_)) => {
                    py.detach(|| self.expand());
                    py.check_signals()?;
                }
                Some(_) => {}
            }
            // Everything before the next unread directory is ready.
            while !matches!(self.stack.last(), None | Some(Node::Dir(_))) {
                match self.stack.pop() {
                    Some(Node::Files(files)) if hits.is_empty() => hits = files,
                    Some(Node::Files(files)) => hits.extend(files),
                    Some(Node::Special(s)) => {
                        special = Some(s);
                        break;
                    }
                    _ => unreachable!(),
                }
            }
        }

        let mut out = Vec::with_capacity(hits.len());
        if self.entries {
            let names = [
                intern!(py, "name").clone(),
                intern!(py, "path").clone(),
                intern!(py, "_lstat").clone(),
                intern!(py, "_stat").clone(),
            ];
            for hit in &hits {
                let name = hit.path.rsplit('/').next().unwrap_or(&hit.path);
                let metadata = hit.metadata.as_deref().expect("read for every entry");
                let stat = stat_result(py, metadata)?;
                let (name, path) = (PyString::new(py, name), PyString::new(py, &native(&hit.path)));
                out.push(new_object(result_type, &names, [&name, &path, &stat, &stat])?);
            }
        } else if self.mode == Mode::Check {
            let factory = ResultFactory::new(py, result_type, self.matcher.get());
            for hit in &hits {
                let path = PyString::new(py, &native(&hit.path));
                out.push(factory.create(path.as_any(), hit.code, hit.index)?);
            }
        } else {
            out.extend(hits.iter().map(|hit| PyString::new(py, &native(&hit.path)).into_any()));
        }
        let files = PyList::new(py, out)?;
        let special = match special {
            None => None,
            Some(Special::Entry { dir, name }) => {
                Some(("entry", native(&dir), name).into_pyobject(py)?.into_any())
            }
            Some(Special::Directory { dir }) => {
                Some(("directory", native(&dir)).into_pyobject(py)?.into_any())
            }
            Some(Special::Cycle { real, first, dir }) => {
                Some(("cycle", real, native(&first), native(&dir)).into_pyobject(py)?.into_any())
            }
        };
        Ok(Some((files, special)))
    }
}
