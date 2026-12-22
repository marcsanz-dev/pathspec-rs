//! Creates `os.stat_result` objects like the ones of `os.DirEntry.stat()`.
//!
//! There is no C API to turn file metadata into that class, so its fields are filled
//! one by one. Which fields there are depends on the platform and on the version of
//! Python; the position of each one is asked to the class itself. `_walk.py` checks
//! once per process that the result is identical to Python's before relying on it.

use std::collections::HashMap;
use std::fs::Metadata;

use pyo3::exceptions::PyOSError;
use pyo3::ffi;
use pyo3::prelude::*;
use pyo3::sync::PyOnceLock;
use pyo3::types::{PyDict, PyInt, PyType};

/// The value of a field.
#[derive(Clone, Copy)]
enum Field {
    Int(i128),
    Float(f64),
}

/// Seconds and nanoseconds since 1970.
type Time = (i64, i64);

fn times(name: [&'static str; 2], (sec, nsec): Time) -> [(&'static str, Field); 2] {
    [
        (name[0], Field::Float(sec as f64 + 1e-9 * nsec as f64)),
        (name[1], Field::Int(sec as i128 * 1_000_000_000 + nsec as i128)),
    ]
}

#[cfg(windows)]
fn fields(m: &Metadata) -> ([i128; 10], Vec<(&'static str, Field)>) {
    use std::os::windows::fs::MetadataExt;
    const READ_ONLY: u32 = 0x1;
    const DIRECTORY: u32 = 0x10;
    // From 100 ns units since 1601.
    let time = |t: u64| -> Time {
        ((t / 10_000_000) as i64 - 11_644_473_600, (t % 10_000_000) as i64 * 100)
    };
    let attributes = m.file_attributes();
    let kind = if attributes & DIRECTORY != 0 { 0o040_111 } else { 0o100_000 };
    let mode = kind | if attributes & READ_ONLY != 0 { 0o444 } else { 0o666 };
    let (atime, mtime, ctime) =
        (time(m.last_access_time()), time(m.last_write_time()), time(m.creation_time()));
    // A directory listing on Windows does not say the inode, device or links.
    let visible =
        [mode, 0, 0, 0, 0, 0, m.file_size() as i128, atime.0 as _, mtime.0 as _, ctime.0 as _];
    let mut hidden = vec![
        ("st_file_attributes", Field::Int(attributes as _)),
        ("st_reparse_tag", Field::Int(0)),
    ];
    hidden.extend(times(["st_atime", "st_atime_ns"], atime));
    hidden.extend(times(["st_mtime", "st_mtime_ns"], mtime));
    hidden.extend(times(["st_ctime", "st_ctime_ns"], ctime));
    hidden.extend(times(["st_birthtime", "st_birthtime_ns"], ctime));
    (visible, hidden)
}

#[cfg(unix)]
fn fields(m: &Metadata) -> ([i128; 10], Vec<(&'static str, Field)>) {
    use std::os::unix::fs::MetadataExt;
    let visible = [
        m.mode() as i128,
        m.ino() as _,
        m.dev() as _,
        m.nlink() as _,
        m.uid() as _,
        m.gid() as _,
        m.size() as _,
        m.atime() as _,
        m.mtime() as _,
        m.ctime() as _,
    ];
    let mut hidden = vec![
        ("st_blksize", Field::Int(m.blksize() as _)),
        ("st_blocks", Field::Int(m.blocks() as _)),
        ("st_rdev", Field::Int(m.rdev() as _)),
    ];
    hidden.extend(times(["st_atime", "st_atime_ns"], (m.atime(), m.atime_nsec())));
    hidden.extend(times(["st_mtime", "st_mtime_ns"], (m.mtime(), m.mtime_nsec())));
    hidden.extend(times(["st_ctime", "st_ctime_ns"], (m.ctime(), m.ctime_nsec())));
    #[cfg(target_os = "macos")]
    {
        use std::os::macos::fs::MetadataExt;
        hidden.push(("st_flags", Field::Int(m.st_flags() as _)));
        hidden.push(("st_gen", Field::Int(m.st_gen() as _)));
        hidden.extend(times(
            ["st_birthtime", "st_birthtime_ns"],
            (m.st_birthtime(), m.st_birthtime_nsec()),
        ));
    }
    (visible, hidden)
}

/// `os.stat_result` and the position of each of its hidden fields.
struct Layout {
    cls: Py<PyType>,
    positions: HashMap<String, usize>,
}

fn layout(py: Python<'_>) -> PyResult<&'static Layout> {
    static LAYOUT: PyOnceLock<Layout> = PyOnceLock::new();
    LAYOUT.get_or_try_init(py, || {
        let cls = py.import("os")?.getattr("stat_result")?.cast_into::<PyType>()?;
        let n: usize = cls.getattr("n_fields")?.extract()?;
        // A result whose value in each field is the position of the field.
        let probe = cls.call1(((0..n).collect::<Vec<_>>(),))?;
        let mut positions = HashMap::new();
        for name in cls.dir()? {
            let name: String = name.extract()?;
            if name.starts_with("st_") {
                positions.insert(name.clone(), probe.getattr(&*name)?.extract()?);
            }
        }
        Ok(Layout { cls: cls.unbind(), positions })
    })
}

/// The `os.stat_result` for the metadata of an entry. On Windows, only as it comes in
/// a directory listing.
pub fn stat_result<'py>(py: Python<'py>, metadata: &Metadata) -> PyResult<Bound<'py, PyAny>> {
    let layout = layout(py)?;
    let (visible, hidden) = fields(metadata);
    // SAFETY: `cls` is a struct sequence type and the GIL is held. New returns a new
    // reference or NULL, and SetItem steals a reference to an item that is only set
    // once, at a position that the class itself reported.
    let out = unsafe {
        let cls = layout.cls.as_ptr().cast();
        Bound::from_owned_ptr_or_err(py, ffi::PyStructSequence_New(cls))?
    };
    let set = |position: usize, value: Bound<'py, PyAny>| unsafe {
        ffi::PyStructSequence_SetItem(out.as_ptr(), position as ffi::Py_ssize_t, value.into_ptr());
    };
    let int = |value: i128| -> PyResult<Bound<'py, PyAny>> {
        Ok(match i64::try_from(value) {
            Ok(small) => PyInt::new(py, small).into_any(),
            Err(_) => value.into_pyobject(py)?.into_any(),
        })
    };
    for (position, value) in visible.into_iter().enumerate() {
        set(position, int(value)?);
    }
    for (name, value) in hidden {
        if let Some(&position) = layout.positions.get(name)
            && position >= visible.len()
        {
            set(
                position,
                match value {
                    Field::Int(value) => int(value)?,
                    Field::Float(value) => value.into_pyobject(py)?.into_any(),
                },
            );
        }
    }
    Ok(out)
}

/// `{name: stat_result}` for the entries of a directory. Only used to check that
/// these results are identical to those of `os.scandir()`.
#[pyfunction]
pub fn directory_stats<'py>(py: Python<'py>, path: &str) -> PyResult<Bound<'py, PyDict>> {
    let out = PyDict::new(py);
    for entry in std::fs::read_dir(path).map_err(PyOSError::new_err)? {
        let entry = entry.map_err(PyOSError::new_err)?;
        let metadata = entry.metadata().map_err(PyOSError::new_err)?;
        if !metadata.is_symlink() {
            out.set_item(entry.file_name(), stat_result(py, &metadata)?)?;
        }
    }
    Ok(out)
}
