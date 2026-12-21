"""
Backend with the internal interface of pathspec (`pathspec.backend._Backend`).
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
	Backend that delegates to the Rust core (:class:`Matcher`).

	Gives the same results as ``SimplePsBackend`` (``gitignore=False``) or
	``SimpleGiBackend`` (``gitignore=True``). Raises :class:`Unsupported` on creation
	if some pattern cannot be translated with an exact guarantee.
	"""

	__slots__ = ("_matcher", "_patterns", "_gitignore", "_simple")

	def __init__(self, patterns: Sequence[Pattern], *, gitignore: bool) -> None:
		regexes: list[str] = []
		indices: list[int] = []
		includes: list[bool] = []
		for index, pattern in enumerate(patterns):
			if pattern.include is None:
				continue  # The simple backends discard no-op patterns too.
			if (
				not isinstance(pattern, RegexPattern)
				or type(pattern).match_file is not _BASE_MATCH_FILE
			):
				raise Unsupported(f"unsupported pattern: {pattern!r}")
			if type(pattern.include) is not bool:
				raise Unsupported(f"include is not a bool: {pattern.include!r}")
			rust = pattern._rust if isinstance(pattern, LazyRegexMixin) else None
			if rust is None:
				regex = pattern.regex
				if regex is None:
					raise Unsupported(f"pattern without regex: {pattern!r}")
				if regex.flags == re.UNICODE and type(regex.pattern) is str:
					rust = fast_translate(regex.pattern)
				if rust is None:
					# Imported here because it is almost never needed (~2 ms).
					from ._translate import translate
					rust = translate(regex.pattern, regex.flags)
			regexes.append(rust)
			indices.append(index)
			includes.append(pattern.include)
		try:
			self._matcher = Matcher(regexes, indices, includes, gitignore)
		except ValueError as e:  # Rust could not compile some regex.
			raise Unsupported(str(e)) from e
		self._patterns = list(patterns)
		self._gitignore = gitignore
		self._simple: Optional[_Backend] = None

	def simple(self) -> _Backend:
		"""pathspec's own backend, for the cases that Rust does not cover."""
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
			# str with surrogates (e.g. file names that are not UTF-8 on Linux).
			return self.simple().match_file(file)

	def check_batch(self, files: list, seps: list[str]):
		return self._matcher.check_batch(files, seps, CheckResult)

	def match_batch(self, files: list, seps: list[str], want_index: bool = False):
		return self._matcher.match_batch(files, seps, want_index)


def pathspec_backend(patterns: Sequence[Pattern]) -> _Backend:
	"""
	Factory for ``PathSpec(..., _test_backend_factory=...)``. If the patterns cannot
	be accelerated, returns pathspec's simple backend.
	"""
	try:
		return RustBackend(patterns, gitignore=False)
	except Unsupported:
		return SimplePsBackend(patterns)


def gitignore_backend(patterns: Sequence[Pattern]) -> _Backend:
	"""Factory for ``GitIgnoreSpec(..., _test_backend_factory=...)``."""
	try:
		return RustBackend(patterns, gitignore=True)
	except Unsupported:
		return SimpleGiBackend(patterns)  # type: ignore[arg-type]
