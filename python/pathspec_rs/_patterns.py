"""
pathspec patterns that postpone `re.compile()` until somebody uses `.regex`.

pathspec compiles every pattern with `re` when it is created, and that is most of
the cost of creating a spec. The Rust core does not need that compiled version, so
here it is only built on request (`pattern.regex`, `pattern ==`,
`pattern.match_file()`...).

It is only postponed when `fast_translate` recognises the regex, which guarantees
that `re.compile` would give no error and no warning. Otherwise it is compiled at
once, with the same errors and warnings as pathspec.
"""

from __future__ import annotations

import re
from typing import Optional

from pathspec.pattern import Pattern
from pathspec.patterns.gitignore.basic import GitIgnoreBasicPattern
from pathspec.patterns.gitignore.spec import GitIgnoreSpecPattern

from ._pathspec_rs import fast_translate


class Unsupported(Exception):
	"""The regex uses something that cannot be translated with an exact guarantee."""


class LazyRegexMixin:
	__slots__ = ()

	def __init__(self, pattern, include: Optional[bool] = None) -> None:
		self._raw = self._compiled = self._rust = None
		if type(pattern) is str and include is None:
			raw, include = self.pattern_to_regex(pattern)  # type: ignore[attr-defined]
			rust = None if raw is None else fast_translate(raw)
			if include is None or rust is not None:
				Pattern.__init__(self, include)  # type: ignore[arg-type]
				self.pattern = pattern
				if include is not None:
					self._raw = raw
					self._rust = rust
				return
			include = None
		super().__init__(pattern, include)  # type: ignore[call-arg]

	@property
	def regex(self) -> Optional[re.Pattern]:
		if self._compiled is None and self._raw is not None:
			self._compiled = re.compile(self._raw)
		return self._compiled

	@regex.setter
	def regex(self, value: Optional[re.Pattern]) -> None:
		self._compiled = value
		self._raw = self._rust = None


class LazySpecPattern(LazyRegexMixin, GitIgnoreSpecPattern):
	__slots__ = ("_raw", "_compiled", "_rust")


class LazyBasicPattern(LazyRegexMixin, GitIgnoreBasicPattern):
	__slots__ = ("_raw", "_compiled", "_rust")


# Same name as the originals in `repr()`.
LazySpecPattern.__name__ = "GitIgnoreSpecPattern"
LazyBasicPattern.__name__ = "GitIgnoreBasicPattern"
