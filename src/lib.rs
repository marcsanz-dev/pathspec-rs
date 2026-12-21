//! Núcleo en Rust de `pathspec-rs`.
//!
//! Recibe las expresiones regulares que genera pathspec (ya traducidas al
//! dialecto de Rust por `pathspec_rs._translate`) y responde lo mismo que los
//! backends "simple" de pathspec:
//!
//! - Modo `PathSpec`: gana el último patrón (índice más alto) que coincide.
//! - Modo `GitIgnoreSpec`: además distingue si la coincidencia vino de un patrón
//!   de directorio (grupo `ps_d`) y aplica las mismas prioridades que
//!   `SimpleGiBackend.match_file()`.
//!
//! Para listas grandes, `match_batch` procesa todas las rutas en una sola
//! llamada y, por encima de un umbral, en paralelo sin el GIL.

mod fast;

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

/// Límite de tamaño de los programas de regex compilados.
const SIZE_LIMIT: usize = 256 << 20;
/// Memoria del DFA perezoso. Con cientos de patrones el valor por defecto se
/// queda corto y el motor cae a un modo mucho más lento (medido: 4,5 s -> 0,11 s).
const DFA_SIZE_LIMIT: usize = 128 << 20;
/// Nombre del grupo que pathspec usa para marcar coincidencias de directorio.
const DIR_GROUP: &str = "(?P<ps_d>";

/// A partir de cuántas rutas `match_batch` usa varios hilos.
static PARALLEL_MIN: AtomicUsize = AtomicUsize::new(16_384);

/// Códigos que devuelve `match_batch` (uno por ruta).
const CODE_NONE: u8 = 0; // ningún patrón coincide -> include = None
const CODE_INCLUDE: u8 = 1; // include = True
const CODE_EXCLUDE: u8 = 2; // include = False
const CODE_FALLBACK: u8 = 3; // no es un str exacto o no es UTF-8 válido: lo resuelve Python

#[pyclass(frozen, module = "pathspec_rs._pathspec_rs")]
struct Matcher {
    set: RegexSet,
    sources: Vec<String>,
    /// Regex individuales, compiladas solo cuando hace falta leer el grupo `ps_d`.
    singles: Vec<OnceLock<Regex>>,
    has_dir_group: Vec<bool>,
    /// Índice original del patrón en `spec.patterns`.
    indices: Vec<usize>,
    includes: Vec<bool>,
    gitignore: bool,
}

fn build_single(src: &str) -> Result<Regex, regex::Error> {
    RegexBuilder::new(src)
        .size_limit(SIZE_LIMIT)
        .dfa_size_limit(DFA_SIZE_LIMIT)
        .build()
}

impl Matcher {
    /// ¿La coincidencia del patrón `si` capturó el grupo de directorio?
    /// Equivale a `bool(match.groupdict().get('ps_d'))` en Python.
    fn dir_mark(&self, si: usize, path: &str) -> bool {
        if !self.has_dir_group[si] {
            return false;
        }
        let re = self.singles[si]
            .get_or_init(|| build_single(&self.sources[si]).expect("validada en new()"));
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
            // PathSpec: el patrón con el índice más alto gana.
            let si = matches.iter().next_back().expect("matched_any");
            return (Some(self.includes[si]), Some(self.indices[si]));
        }
        // GitIgnoreSpec: réplica literal de SimpleGiBackend.match_file() con
        // los patrones recorridos en orden inverso.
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
}

/// Réplica de `pathspec.util.normalize_file()` para un `str`.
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

/// Devuelve el texto de un `str` exacto (no subclases) o `None`.
fn exact_str<'a>(item: &'a Bound<'_, PyAny>) -> Option<&'a str> {
    let s = item.cast_exact::<PyString>().ok()?;
    s.to_str().ok()
}

impl Matcher {
    /// Normaliza y comprueba todas las rutas: `(código, índice)` por ruta.
    fn batch(&self, py: Python<'_>, paths: &Bound<'_, PyList>, seps: &[String]) -> Vec<(u8, i64)> {
        if paths.len() < PARALLEL_MIN.load(Ordering::Relaxed) {
            // Lista pequeña: sin copias y sin hilos.
            return paths
                .iter()
                .map(|item| match exact_str(&item) {
                    Some(s) => self.code(Some(&normalize(s, seps))),
                    None => self.code(None),
                })
                .collect();
        }
        // Lista grande: copiar las rutas (ya normalizadas) para poder soltar el
        // GIL y repartir el trabajo entre hilos.
        let owned: Vec<Option<String>> = paths
            .iter()
            .map(|item| exact_str(&item).map(|s| normalize(s, seps).into_owned()))
            .collect();
        py.detach(|| owned.par_iter().map(|p| self.code(p.as_deref())).collect())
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
                "regexes, indices e includes deben tener la misma longitud",
            ));
        }
        let set = RegexSetBuilder::new(&regexes)
            .size_limit(SIZE_LIMIT)
            .dfa_size_limit(DFA_SIZE_LIMIT)
            .build()
            .map_err(|e| PyValueError::new_err(e.to_string()))?;
        let has_dir_group: Vec<bool> = regexes
            .iter()
            .map(|r| gitignore && r.contains(DIR_GROUP))
            .collect();
        // Las regex sueltas (para leer el grupo `ps_d`) se compilan bajo demanda:
        // si el RegexSet con todas ellas compiló con estos mismos límites, cada
        // una por separado también compila. Compilarlas todas aquí costaba
        // ~50 ms con 300 patrones.
        let singles = (0..regexes.len()).map(|_| OnceLock::new()).collect();
        Ok(Matcher {
            set,
            sources: regexes,
            singles,
            has_dir_group,
            indices,
            includes,
            gitignore,
        })
    }

    /// Igual que `_Backend.match_file()`: devuelve `(include, index)`.
    fn match_file(&self, path: &str) -> (Option<bool>, Option<usize>) {
        self.check(path)
    }

    /// Normaliza y comprueba una lista entera de rutas en una sola llamada.
    ///
    /// Devuelve `(codes, indices)`: `codes` es un `bytes` con un código por ruta
    /// (ver CODE_*), e `indices` la lista de índices de patrón (-1 si ninguno)
    /// si `want_index` es verdadero.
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

    /// Como `match_batch`, pero devuelve directamente la lista de `CheckResult`.
    ///
    /// Crear los objetos desde Python es lo más caro de `check_files()`: es una
    /// dataclass congelada y su `__init__` hace tres `object.__setattr__`. Aquí
    /// se hace lo mismo con la API de C, sin ejecutar bytecode.
    ///
    /// Las posiciones que Rust no puede resolver quedan a `None` y su índice se
    /// devuelve en la segunda lista para que las rellene Python.
    fn check_batch<'py>(
        &self,
        py: Python<'py>,
        paths: &Bound<'py, PyList>,
        seps: Vec<String>,
        cls: &Bound<'py, PyType>,
    ) -> PyResult<(Bound<'py, PyList>, Vec<usize>)> {
        let results = self.batch(py, paths, &seps);
        let names = [
            intern!(py, "file"),
            intern!(py, "include"),
            intern!(py, "index"),
        ];
        let none = py.None().into_bound(py);
        let yes = PyBool::new(py, true).to_owned().into_any();
        let no = PyBool::new(py, false).to_owned().into_any();
        let max = self.indices.iter().max().map_or(0, |m| m + 1);
        let ints: Vec<Bound<'py, PyInt>> = (0..max).map(|i| PyInt::new(py, i)).collect();
        let mut pending = Vec::new();
        let mut out: Vec<Bound<'py, PyAny>> = Vec::with_capacity(results.len());
        for (pos, (item, &(code, index))) in paths.iter().zip(&results).enumerate() {
            let (include, index) = match code {
                CODE_NONE => (&none, &none),
                CODE_INCLUDE => (&yes, ints[index as usize].as_any()),
                CODE_EXCLUDE => (&no, ints[index as usize].as_any()),
                _ => {
                    pending.push(pos);
                    out.push(none.clone());
                    continue;
                }
            };
            // SAFETY: `cls` es un tipo de Python vivo y tenemos el GIL.
            // PyType_GenericAlloc devuelve una referencia nueva (o NULL con la
            // excepción puesta) y PyObject_GenericSetAttr equivale a
            // `object.__setattr__`, que es lo que usa la propia dataclass.
            let obj = unsafe {
                Bound::from_owned_ptr_or_err(py, ffi::PyType_GenericAlloc(cls.as_type_ptr(), 0))?
            };
            for (name, value) in names.iter().zip([&item, include, index]) {
                let rc = unsafe {
                    ffi::PyObject_GenericSetAttr(obj.as_ptr(), name.as_ptr(), value.as_ptr())
                };
                if rc != 0 {
                    return Err(PyErr::fetch(py));
                }
            }
            out.push(obj);
        }
        Ok((PyList::new(py, out)?, pending))
    }

    fn __len__(&self) -> usize {
        self.sources.len()
    }
}

/// Cambia el umbral a partir del cual `match_batch` usa varios hilos.
/// Útil para medir; 0 = siempre en paralelo, un número enorme = nunca.
#[pyfunction]
fn set_parallel_min(n: usize) {
    PARALLEL_MIN.store(n, Ordering::Relaxed);
}

#[pyfunction]
fn get_parallel_min() -> usize {
    PARALLEL_MIN.load(Ordering::Relaxed)
}

/// Traduce una regex generada por pathspec, o `None` si no es una de las formas
/// conocidas (ver `fast.rs`).
#[pyfunction]
fn fast_translate(regex: &str) -> Option<String> {
    fast::translate(regex)
}

#[pymodule]
fn _pathspec_rs(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_class::<Matcher>()?;
    m.add_function(wrap_pyfunction!(fast_translate, m)?)?;
    m.add_function(wrap_pyfunction!(set_parallel_min, m)?)?;
    m.add_function(wrap_pyfunction!(get_parallel_min, m)?)?;
    m.add("CODE_FALLBACK", CODE_FALLBACK)?;
    Ok(())
}
