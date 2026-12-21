"""
Backend compatible con la interfaz interna `pathspec.backend._Backend`.
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from typing import Optional

from pathspec.backend import _Backend
from pathspec.pattern import Pattern, RegexPattern
from pathspec.util import CheckResult
from pathspec._backends.simple.gitignore import SimpleGiBackend
from pathspec._backends.simple.pathspec import SimplePsBackend

from ._pathspec_rs import Matcher, fast_translate
from ._patterns import LazyRegexMixin, Unsupported

_BASE_MATCH_FILE = RegexPattern.match_file


class RustBackend(_Backend):
	"""
	Backend que delega en el núcleo Rust (:class:`Matcher`).

	Da los mismos resultados que ``SimplePsBackend`` (``gitignore=False``) o
	``SimpleGiBackend`` (``gitignore=True``). Lanza :class:`Unsupported` al
	construirse si algún patrón no se puede traducir con garantías.
	"""

	__slots__ = ("_matcher", "_patterns", "_gitignore", "_simple")

	def __init__(self, patterns: Sequence[Pattern], *, gitignore: bool) -> None:
		regexes: list[str] = []
		indices: list[int] = []
		includes: list[bool] = []
		for index, pattern in enumerate(patterns):
			if pattern.include is None:
				continue  # Los backends simple también descartan los no-op.
			if (
				not isinstance(pattern, RegexPattern)
				or type(pattern).match_file is not _BASE_MATCH_FILE
			):
				raise Unsupported(f"patrón no soportado: {pattern!r}")
			if type(pattern.include) is not bool:
				raise Unsupported(f"include no booleano: {pattern.include!r}")
			rust = pattern._rust if isinstance(pattern, LazyRegexMixin) else None
			if rust is None:
				regex = pattern.regex
				if regex is None:
					raise Unsupported(f"patrón sin regex: {pattern!r}")
				if regex.flags == re.UNICODE and type(regex.pattern) is str:
					rust = fast_translate(regex.pattern)
				if rust is None:
					# Se importa aquí porque casi nunca hace falta (~2 ms).
					from ._translate import translate
					rust = translate(regex.pattern, regex.flags)
			regexes.append(rust)
			indices.append(index)
			includes.append(pattern.include)
		try:
			self._matcher = Matcher(regexes, indices, includes, gitignore)
		except ValueError as e:  # Rust no pudo compilar alguna regex.
			raise Unsupported(str(e)) from e
		self._patterns = list(patterns)
		self._gitignore = gitignore
		self._simple: Optional[_Backend] = None

	def simple(self) -> _Backend:
		"""Backend original de pathspec, para los casos que Rust no cubre."""
		if self._simple is None:
			cls = SimpleGiBackend if self._gitignore else SimplePsBackend
			self._simple = cls(self._patterns)  # type: ignore[arg-type]
		return self._simple

	def match_file(self, file: str) -> tuple[Optional[bool], Optional[int]]:
		if type(file) is not str:
			return self.simple().match_file(file)
		try:
			return self._matcher.match_file(file)
		except UnicodeEncodeError:
			# str con surrogates (p. ej. nombres de archivo no UTF-8 en Linux).
			return self.simple().match_file(file)

	def check_batch(self, files: list, seps: list[str]):
		return self._matcher.check_batch(files, seps, CheckResult)

	def match_batch(self, files: list, seps: list[str], want_index: bool = False):
		return self._matcher.match_batch(files, seps, want_index)


def pathspec_backend(patterns: Sequence[Pattern]) -> _Backend:
	"""
	Fábrica para ``PathSpec(..., _test_backend_factory=...)``. Si los patrones
	no se pueden acelerar, devuelve el backend simple de pathspec.
	"""
	try:
		return RustBackend(patterns, gitignore=False)
	except Unsupported:
		return SimplePsBackend(patterns)


def gitignore_backend(patterns: Sequence[Pattern]) -> _Backend:
	"""Fábrica para ``GitIgnoreSpec(..., _test_backend_factory=...)``."""
	try:
		return RustBackend(patterns, gitignore=True)
	except Unsupported:
		return SimpleGiBackend(patterns)  # type: ignore[arg-type]
