"""
Patrones de pathspec que retrasan `re.compile()` hasta que alguien usa `.regex`.

pathspec compila cada patrón con `re` al crearlo, y eso es la mayor parte del
coste de crear un spec. El núcleo Rust no necesita esa versión compilada, así
que aquí solo se compila si alguien la pide (`pattern.regex`, `pattern ==`,
`pattern.match_file()`...).

Solo se retrasa cuando `fast_translate` reconoce la regex, lo que garantiza que
`re.compile` no daría ni error ni avisos. En cualquier otro caso se compila al
momento, con los mismos errores y avisos que pathspec.
"""

from __future__ import annotations

import re
from typing import Optional

from pathspec.pattern import Pattern
from pathspec.patterns.gitignore.basic import GitIgnoreBasicPattern
from pathspec.patterns.gitignore.spec import GitIgnoreSpecPattern

from ._pathspec_rs import fast_translate


class Unsupported(Exception):
	"""La regex usa algo que no se puede traducir con garantías."""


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


# Mismo nombre que los originales en `repr()`.
LazySpecPattern.__name__ = "GitIgnoreSpecPattern"
LazyBasicPattern.__name__ = "GitIgnoreBasicPattern"
