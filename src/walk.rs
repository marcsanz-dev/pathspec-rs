//! Directory walking for `match_tree_files()`, `check_tree_files()` and
//! `match_tree_entries()`.
//!
//! Produces exactly the files that `pathspec.util.iter_tree_files()` yields (or the
//! files and directories of `iter_tree_entries()`), in the same order, but reads
//! several directories ahead in parallel and matches each file where it is found, so
//! a path that is not going to be returned never becomes a Python object.
//!
//! Directories, regular files and links to them are handled here. What is really
//! odd (names that are not valid Unicode, directories that cannot be read, links
//! that give an error...) is handed back to Python as a [`Special`], in its place
//! in the sequence, and is resolved there by pathspec's own rules.
//!
//! pathspec resolves the real path of every directory to detect link cycles,
//! which is most of what a walk costs. A plain directory inside a plain
//! directory cannot form a cycle, so here that check is only made below a
//! followed link (see [`Link`]).

use std::ffi::OsString;
use std::fs::Metadata;
use std::path::{MAIN_SEPARATOR, MAIN_SEPARATOR_STR, Path, PathBuf};
use std::sync::atomic::{AtomicUsize, Ordering};
use std::sync::{Arc, OnceLock};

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

/// Windows only opens longer directory paths if the machine and the program are
/// configured for it. If they are not, Rust would open them anyway and Python would
/// give an error, so that is left to Python.
const WINDOWS_LONG_PATH: usize = 240;

#[cfg(windows)]
fn long_paths_enabled() -> bool {
    use std::ffi::{CStr, c_char, c_void};
    #[link(name = "kernel32")]
    unsafe extern "system" {
        fn GetModuleHandleA(name: *const c_char) -> *mut c_void;
        fn GetProcAddress(module: *mut c_void, name: *const c_char) -> *const c_void;
    }
    const DLL: &CStr = c"ntdll.dll";
    const FUNCTION: &CStr = c"RtlAreLongPathsEnabled";
    static ENABLED: OnceLock<bool> = OnceLock::new();
    // SAFETY: ntdll is loaded in every process, and the function, which only exists
    // since Windows 10 1607, takes nothing and returns a BOOLEAN.
    *ENABLED.get_or_init(|| unsafe {
        let function = GetProcAddress(GetModuleHandleA(DLL.as_ptr()), FUNCTION.as_ptr());
        !function.is_null()
            && std::mem::transmute::<*const c_void, extern "system" fn() -> u8>(function)() != 0
    })
}

#[cfg(not(windows))]
fn long_paths_enabled() -> bool {
    true
}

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
    /// Only when walking entries, for a link: the metadata of what it points to.
    target: Option<Box<Metadata>>,
}

/// Where a chain of plain directories starts: the root, or a followed link.
struct Link {
    /// Relative to the root.
    start: String,
    /// Real path of `start`.
    real: String,
    /// Real path and relative path of every directory above.
    ancestors: Vec<(String, String)>,
}

impl Link {
    /// Real path of `dir`, which is `start` or a plain directory below it.
    fn real_path(&self, dir: &str) -> Option<String> {
        let mut real = PathBuf::from(&self.real);
        let below = dir[self.start.len()..].trim_start_matches('/');
        if !below.is_empty() {
            real.push(&*native(below));
        }
        real.into_os_string().into_string().ok()
    }

    /// Real path and relative path of every directory from the root to `dir`,
    /// included: what pathspec's `memo` contains while it lists it.
    fn ancestors_of(&self, dir: &str) -> Option<Vec<(String, String)>> {
        let mut out = self.ancestors.clone();
        out.push((self.real.clone(), self.start.clone()));
        let from = self.start.len();
        let ends = dir[from..].char_indices().filter(|&(i, c)| c == '/' && i + from > 0);
        for end in ends.map(|(i, _)| i + from).chain([dir.len()]).filter(|&end| end > from) {
            out.push((self.real_path(&dir[..end])?, dir[..end].to_owned()));
        }
        Some(out)
    }
}

/// A directory to read.
struct Dir {
    /// Relative to the root.
    path: String,
    /// The last followed link above it. `None` is the start of the walk.
    link: Option<Arc<Link>>,
}

/// Something Python has to resolve.
enum Special {
    /// Entry `name` of directory `dir`: an odd name, a link with an error...
    Entry { dir: Dir, name: OsString },
    /// A directory that has to be walked entirely by pathspec's own code.
    Directory { dir: Dir },
    /// The directory is one of its own ancestors: (real path, first, second).
    Cycle { real: String, first: String, dir: String },
}

enum Node {
    Files(Vec<Hit>),
    Dir(Dir),
    Special(Special),
}

#[pyclass(module = "pathspec_rs._pathspec_rs")]
pub struct Walker {
    matcher: Py<Matcher>,
    root: PathBuf,
    mode: Mode,
    /// Return `TreeEntry` objects, also for directories.
    entries: bool,
    follow_links: bool,
    start: Link,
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

/// Same as `os.path.realpath()` for a path that exists. `None` if in doubt.
fn real_path(path: &Path) -> Option<String> {
    let real = std::fs::canonicalize(path).ok()?.into_os_string().into_string().ok()?;
    if cfg!(not(windows)) {
        return Some(real);
    }
    // Python removes the prefix `\\?\` unless the path needs it.
    let short = real.strip_prefix(r"\\?\")?;
    let plain = short.as_bytes().get(1) == Some(&b':')
        && short.len() < WINDOWS_LONG_PATH
        && !short.split('\\').any(|name| name.ends_with(['.', ' ']));
    plain.then(|| short.to_owned())
}

/// Takes the accumulated files as a node, if there are any.
fn take(files: &mut Vec<Hit>) -> Option<Node> {
    (!files.is_empty()).then(|| Node::Files(std::mem::take(files)))
}

impl Walker {
    fn link<'a>(&'a self, dir: &'a Dir) -> &'a Link {
        dir.link.as_deref().unwrap_or(&self.start)
    }

    /// If `dir` is really one of the directories above it, returns the cycle.
    fn cycle(&self, dir: &Dir) -> Option<Special> {
        let link = self.link(dir);
        if link.ancestors.is_empty() {
            return None;
        }
        let real = link.real_path(&dir.path)?;
        let (_, first) = link.ancestors.iter().find(|(r, _)| *r == real)?;
        Some(Special::Cycle { real, first: first.clone(), dir: dir.path.clone() })
    }

    /// The link `path`, in `dir`, points to a directory: the start of a new chain.
    fn follow(&self, dir: &Dir, path: &str, full: &Path) -> Option<Node> {
        let link = Link {
            start: path.to_owned(),
            real: real_path(full)?,
            ancestors: self.link(dir).ancestors_of(&dir.path)?,
        };
        Some(Node::Dir(Dir { path: path.to_owned(), link: Some(Arc::new(link)) }))
    }

    /// The result for a file or directory, if it is one of those wanted.
    fn hit(&self, matcher: &Matcher, path: String) -> Option<Hit> {
        let (code, index) = matcher.code(Some(&path));
        let wanted = match self.mode {
            Mode::Match => code == CODE_INCLUDE,
            Mode::Negate => code != CODE_INCLUDE,
            Mode::Check => true,
        };
        wanted.then_some(Hit { path, code, index, metadata: None, target: None })
    }

    /// Resolves an entry of `dir`: the result it gives, if any, and the directory to
    /// walk after it, if it is one. `Err` means that Python has to do it.
    #[allow(clippy::type_complexity)]
    fn entry(
        &self,
        matcher: &Matcher,
        dir: &Dir,
        entry: &std::fs::DirEntry,
        name: &str,
    ) -> Result<(Option<Hit>, Option<Node>), ()> {
        let kind = entry.file_type().map_err(drop)?;
        let path = join(&dir.path, name);
        let reparse_point = is_reparse_point(entry).map_err(drop)?;
        if !kind.is_symlink() && !reparse_point {
            // pathspec reads the metadata of everything, and reports the errors.
            let metadata = self.entries.then(|| entry.metadata()).transpose().map_err(drop)?;
            let node = kind
                .is_dir()
                .then(|| Node::Dir(Dir { path: path.clone(), link: dir.link.clone() }));
            // Sockets, devices...: pathspec does not return them.
            let returned = kind.is_file() || (kind.is_dir() && self.entries);
            let hit = returned.then(|| self.hit(matcher, path)).flatten();
            return Ok((hit.map(|hit| Hit { metadata: metadata.map(Box::new), ..hit }), node));
        }

        if cfg!(windows) && self.entries {
            return Err(()); // Their metadata has more fields.
        }
        let full = entry.path();
        let target = if kind.is_symlink() {
            match std::fs::metadata(&full) {
                Ok(target) => Some(target),
                // A broken link. On Windows it can also be a junction.
                Err(e) if e.kind() == std::io::ErrorKind::NotFound && cfg!(not(windows)) => None,
                Err(_) => return Err(()),
            }
        } else {
            // Windows: files in the cloud, deduplicated... Python sees them as normal.
            if kind.is_file() {
                return Ok((self.hit(matcher, path), None));
            }
            Some(entry.metadata().map_err(drop)?)
        };
        let is_dir = target.as_ref().is_some_and(|t| t.is_dir());
        if self.entries {
            // Without a target there is an error to report.
            let target = target.ok_or(())?;
            let metadata = entry.metadata().map_err(drop)?;
            let node = match is_dir && self.follow_links {
                true => Some(self.follow(dir, &path, &full).ok_or(())?),
                false => None,
            };
            let hit = self.hit(matcher, path).map(|hit| Hit {
                metadata: Some(Box::new(metadata)),
                target: Some(Box::new(target)),
                ..hit
            });
            return Ok((hit, node));
        }
        if is_dir && self.follow_links {
            return Ok((None, Some(self.follow(dir, &path, &full).ok_or(())?)));
        }
        if is_dir && cfg!(windows) {
            return Err(()); // Python walks junctions even if links are not followed.
        }
        let returned = !self.follow_links || target.is_some_and(|t| t.is_file());
        Ok((returned.then(|| self.hit(matcher, path)).flatten(), None))
    }

    /// Reads one directory. The order is the one given by the system, which is
    /// also the one of `os.scandir()`.
    fn scan(&self, matcher: &Matcher, dir: Dir) -> Vec<Node> {
        if let Some(cycle) = self.cycle(&dir) {
            return vec![Node::Special(cycle)];
        }
        let mut full = self.root.clone();
        full.push(&*native(&dir.path));
        let too_long = cfg!(windows) && full.as_os_str().len() >= WINDOWS_LONG_PATH;
        // On any error Python repeats the read, so that the exception is its own.
        let by_python = |dir| vec![Node::Special(Special::Directory { dir })];
        if too_long && !long_paths_enabled() {
            return by_python(dir);
        }
        let Ok(entries) = std::fs::read_dir(&full) else {
            return by_python(dir);
        };

        let mut nodes = Vec::new();
        let mut files: Vec<Hit> = Vec::new();
        for entry in entries {
            let Ok(entry) = entry else {
                return by_python(dir);
            };
            let name = entry.file_name();
            let result = match name.to_str() {
                Some(name) => self.entry(matcher, &dir, &entry, name),
                None => Err(()),
            };
            let node = match result {
                Ok((hit, node)) => {
                    files.extend(hit);
                    node
                }
                Err(()) => {
                    let dir = Dir { path: dir.path.clone(), link: dir.link.clone() };
                    Some(Node::Special(Special::Entry { dir, name }))
                }
            };
            if let Some(node) = node {
                nodes.extend(take(&mut files));
                nodes.push(node);
            }
        }
        nodes.extend(take(&mut files));
        nodes
    }

    /// The directories above `dir`, and itself, for Python.
    fn ancestors_for_python(&self, dir: &Dir) -> Vec<(String, String)> {
        // It can only fail for paths that are not Unicode, and those never get here.
        let ancestors = self.link(dir).ancestors_of(&dir.path).unwrap_or_default();
        ancestors.into_iter().map(|(real, path)| (real, native(&path).into_owned())).collect()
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
            Node::Dir(dir) => this.scan(matcher, dir),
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
        follow_links: bool,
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
            follow_links,
            stack: vec![Node::Dir(Dir { path: start.clone(), link: None })],
            start: Link { start, real: real_start, ancestors },
            read_ahead: 1,
        }
    }

    /// Returns `(files, special)` or `None` at the end of the walk.
    ///
    /// `files` are the next results: paths, or instances of `result_type`, which
    /// must be `CheckResult` when checking and `TreeEntry` when walking entries. `special`
    /// is what comes right after them, if Python has to resolve it:
    /// `("entry", dir, ancestors, name)`, `("directory", dir, ancestors)` or
    /// `("cycle", real, first, second)`. `ancestors` are the pairs (real path, path)
    /// of the directories from the root to `dir`.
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
                let lstat = stat_result(py, metadata)?;
                let stat = match hit.target.as_deref() {
                    Some(target) => stat_result(py, target)?,
                    None => lstat.clone(),
                };
                let (name, path) = (PyString::new(py, name), PyString::new(py, &native(&hit.path)));
                out.push(new_object(result_type, &names, [&name, &path, &lstat, &stat])?);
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
                let ancestors = self.ancestors_for_python(&dir);
                Some(("entry", native(&dir.path), ancestors, name).into_pyobject(py)?.into_any())
            }
            Some(Special::Directory { dir }) => {
                let ancestors = self.ancestors_for_python(&dir);
                Some(("directory", native(&dir.path), ancestors).into_pyobject(py)?.into_any())
            }
            Some(Special::Cycle { real, first, dir }) => {
                Some(("cycle", real, native(&first), native(&dir)).into_pyobject(py)?.into_any())
            }
        };
        Ok(Some((files, special)))
    }
}
