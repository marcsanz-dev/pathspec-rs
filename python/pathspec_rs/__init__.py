"""
pathspec-rs: a Rust engine for `pathspec`, with the same API.

As a drop-in replacement::

	from pathspec_rs import GitIgnoreSpec, PathSpec

	spec = GitIgnoreSpec.from_lines(open(".gitignore"))
	ignored = list(spec.match_files(paths))

The classes are subclasses of pathspec's own (``isinstance`` still works) and give
exactly the same results as its "simple" backend. If a spec uses something that
cannot be accelerated with an exact guarantee (custom patterns, regexes with
lookarounds, paths that are not ``str``...), that part is done by pathspec's
original code.

The backend can also be used on its own::

	pathspec.GitIgnoreSpec.from_lines(lines, _test_backend_factory=pathspec_rs.gitignore_backend)
"""

from ._backend import (
	RustBackend,
	gitignore_backend,
	pathspec_backend,
)
from ._pathspec_rs import (
	get_parallel_min,
	get_walk_threads,
	set_parallel_min,
	set_walk_threads,
)
from ._patterns import Unsupported
from ._spec import GitIgnoreSpec, PathSpec

__all__ = [
	"GitIgnoreSpec",
	"PathSpec",
	"RustBackend",
	"Unsupported",
	"get_parallel_min",
	"get_walk_threads",
	"gitignore_backend",
	"pathspec_backend",
	"set_parallel_min",
	"set_walk_threads",
	"translate",
]

__version__ = "0.1.0"


def translate(pattern: str, flags: int = 0) -> str:
	"""Translate a Python regex to the syntax of Rust (see `_translate.py`)."""
	from ._translate import translate as _impl
	return _impl(pattern, flags)
