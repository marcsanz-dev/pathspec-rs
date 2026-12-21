"""
pathspec-rs: backend en Rust para `pathspec`, compatible con su API.

Uso como reemplazo directo::

	from pathspec_rs import GitIgnoreSpec, PathSpec

	spec = GitIgnoreSpec.from_lines(open(".gitignore"))
	ignored = list(spec.match_files(paths))

Las clases son subclases de las de pathspec (``isinstance`` sigue funcionando)
y dan exactamente los mismos resultados que el backend "simple". Si un spec usa
algo que no se puede acelerar con garantías (patrones propios, regex con
lookarounds, rutas que no son ``str``...), se usa el código original de
pathspec para esa parte.

También se puede usar solo el backend::

	pathspec.GitIgnoreSpec.from_lines(lines, _test_backend_factory=pathspec_rs.gitignore_backend)
"""

from ._backend import (
	RustBackend,
	gitignore_backend,
	pathspec_backend,
)
from ._pathspec_rs import get_parallel_min, set_parallel_min
from ._patterns import Unsupported
from ._spec import GitIgnoreSpec, PathSpec

__all__ = [
	"GitIgnoreSpec",
	"PathSpec",
	"RustBackend",
	"Unsupported",
	"get_parallel_min",
	"gitignore_backend",
	"pathspec_backend",
	"set_parallel_min",
	"translate",
]

__version__ = "0.1.0"


def translate(pattern: str, flags: int = 0) -> str:
	"""Traduce una regex de Python al dialecto de Rust (ver `_translate.py`)."""
	from ._translate import translate as _impl
	return _impl(pattern, flags)
