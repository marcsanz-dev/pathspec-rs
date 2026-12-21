r"""
Translation of Python regular expressions (`re`) to the syntax of Rust's `regex`
crate, without changing their meaning.

Instead of rewriting the text of the regex by hand, Python's own parser
(`re._parser` / `sre_parse`) provides the syntax tree, and the Rust regex is
generated node by node. This avoids silent differences such as:

- `[[:alpha:]]`: in Python, a class with the characters `[:alph` followed by `]`;
  in Rust it would be the POSIX class "alphabetic".
- `&&`, `--`, `~~` inside a class: in Rust they are set operations.
- `$`: in Python it also matches right before a final `\n`; not in Rust.
- `\d`, `\w`, `\s`: Python and Rust use slightly different Unicode definitions.
  The exact sets that Python uses are generated here.

Any construct that Rust does not support in the same way (lookarounds,
backreferences, `\b`, atomic groups...) raises `Unsupported`, and pathspec-rs then
uses pathspec's original backend for that spec. It never risks giving a different
result.
"""

from __future__ import annotations

import re
import sys
import warnings
from functools import lru_cache

if sys.version_info >= (3, 11):
	import re._constants as _c  # type: ignore[import-not-found]
	import re._parser as _p  # type: ignore[import-not-found]
else:  # pragma: no cover
	import sre_constants as _c
	import sre_parse as _p


from ._patterns import Unsupported

_MAXREPEAT = _c.MAXREPEAT
_SAFE = frozenset("abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_")

# Python flags that can be translated.
_I, _S, _M, _X, _A, _U, _L = (re.IGNORECASE, re.DOTALL, re.MULTILINE, re.VERBOSE,
							  re.ASCII, re.UNICODE, re.LOCALE)


def _lit(cp: int) -> str:
	"""A literal character, safe both outside and inside a class."""
	ch = chr(cp)
	if ch in _SAFE:
		return ch
	return f"\\x{{{cp:X}}}"


@lru_cache(maxsize=None)
def _category_class(name: str, ascii_only: bool) -> str:
	"""
	Contents (without brackets) of the exact set of characters that Python considers
	`\\d`, `\\s` or `\\w` in a `str` pattern.
	"""
	probe = re.compile({"digit": r"\d", "space": r"\s", "word": r"\w"}[name],
					   re.ASCII if ascii_only else 0)
	limit = 128 if ascii_only else sys.maxunicode + 1
	ranges: list[tuple[int, int]] = []
	start = None
	for cp in range(limit):
		hit = probe.fullmatch(chr(cp)) is not None
		if hit and start is None:
			start = cp
		elif not hit and start is not None:
			ranges.append((start, cp - 1))
			start = None
	if start is not None:
		ranges.append((start, limit - 1))
	return "".join(_lit(a) if a == b else f"{_lit(a)}-{_lit(b)}" for a, b in ranges)


_CATEGORIES = {
	_c.CATEGORY_DIGIT: ("digit", False),
	_c.CATEGORY_NOT_DIGIT: ("digit", True),
	_c.CATEGORY_SPACE: ("space", False),
	_c.CATEGORY_NOT_SPACE: ("space", True),
	_c.CATEGORY_WORD: ("word", False),
	_c.CATEGORY_NOT_WORD: ("word", True),
}


class _Emitter:
	def __init__(self, flags: int, group_names: dict[int, str]):
		self.ascii = bool(flags & _A)
		self.group_names = group_names

	def category(self, code) -> str:
		"""Class (with brackets) equivalent to one of Python's categories."""
		if code not in _CATEGORIES:
			raise Unsupported(f"category {code}")
		name, negated = _CATEGORIES[code]
		body = _category_class(name, self.ascii)
		return f"[^{body}]" if negated else f"[{body}]"

	def seq(self, items, flags: int) -> str:
		return "".join(self.node(op, av, flags) for op, av in items)

	def node(self, op, av, flags: int) -> str:
		if op is _c.LITERAL:
			return _lit(av)
		if op is _c.NOT_LITERAL:
			return f"[^{_lit(av)}]"
		if op is _c.ANY:
			# Without DOTALL, `.` does not match "\n" in Python nor in Rust.
			return "(?s:.)" if flags & _S else "[^\\n]"
		if op is _c.IN:
			return self.charclass(av)
		if op is _c.AT:
			return self.at(av, flags)
		if op is _c.BRANCH:
			_, alternatives = av
			return "(?:" + "|".join(self.seq(a, flags) for a in alternatives) + ")"
		if op is _c.SUBPATTERN:
			return self.subpattern(av, flags)
		if op in (_c.MAX_REPEAT, _c.MIN_REPEAT):
			lo, hi, item = av
			inner = "(?:" + self.seq(item, flags) + ")"
			if hi is _MAXREPEAT or hi == _MAXREPEAT:
				q = "*" if lo == 0 else "+" if lo == 1 else f"{{{lo},}}"
			elif lo == hi:
				q = f"{{{lo}}}"
			elif lo == 0 and hi == 1:
				q = "?"
			else:
				q = f"{{{lo},{hi}}}"
			return inner + q + ("?" if op is _c.MIN_REPEAT else "")
		if op is _c.CATEGORY:  # pragma: no cover (only appears inside IN)
			return self.category(av)
		raise Unsupported(f"operation {op}")

	def charclass(self, items) -> str:
		parts: list[str] = []
		negate = False
		for op, av in items:
			if op is _c.NEGATE:
				negate = True
			elif op is _c.LITERAL:
				parts.append(_lit(av))
			elif op is _c.RANGE:
				lo, hi = av
				parts.append(f"{_lit(lo)}-{_lit(hi)}")
			elif op is _c.CATEGORY:
				# Nested class: Rust accepts [a[^b]] and [a[b]].
				parts.append(self.category(av))
			else:
				raise Unsupported(f"class member {op}")
		if not parts:
			raise Unsupported("empty class")
		return "[" + ("^" if negate else "") + "".join(parts) + "]"

	def at(self, code, flags: int) -> str:
		multiline = bool(flags & _M)
		if code is _c.AT_BEGINNING:
			return "(?m:^)" if multiline else "\\A"
		if code is _c.AT_BEGINNING_STRING:
			return "\\A"
		if code is _c.AT_END:
			# Python: end of the text or right before a final "\n".
			return "(?m:$)" if multiline else "(?:\\n?\\z)"
		if code is _c.AT_END_STRING:
			return "\\z"
		raise Unsupported(f"anchor {code}")  # \b and \B: different definitions

	def subpattern(self, av, flags: int) -> str:
		group, add_flags, del_flags, item = av
		new_flags = (flags | add_flags) & ~del_flags
		if (add_flags | del_flags) & (_A | _L | _U):
			raise Unsupported("local ASCII/LOCALE/UNICODE flags")
		body = self.seq(item, new_flags)
		on = "".join(f for f, bit in (("i", _I), ("s", _S), ("m", _M)) if add_flags & bit)
		off = "".join(f for f, bit in (("i", _I), ("s", _S), ("m", _M)) if del_flags & bit)
		if on or off:
			body = f"(?{on}{'-' + off if off else ''}:{body})"
		if group is None:
			return f"(?:{body})"
		name = self.group_names.get(group)
		return f"(?P<{name}>{body})" if name else f"({body})"


def _uses_local_ignorecase(items) -> bool:
	"""Does some group turn on (?i:...) locally?"""
	for op, av in items:
		if op is _c.SUBPATTERN:
			_group, add_flags, _del, sub = av
			if add_flags & _I or _uses_local_ignorecase(sub):
				return True
		elif op is _c.BRANCH:
			if any(_uses_local_ignorecase(alt) for alt in av[1]):
				return True
		elif op in (_c.MAX_REPEAT, _c.MIN_REPEAT):
			if _uses_local_ignorecase(av[2]):
				return True
	return False


def _check_end_anchors(items, tail: bool) -> None:
	"""
	In Python `$` does not consume the final `\\n`; its equivalent in Rust does. They
	are only the same if `$` is the last thing to be evaluated, so it is not
	translated anywhere else.
	"""
	last = len(items) - 1
	for i, (op, av) in enumerate(items):
		is_tail = tail and i == last
		if op is _c.AT and av is _c.AT_END and not is_tail:
			raise Unsupported("$ in the middle of the regex")
		if op is _c.SUBPATTERN:
			_check_end_anchors(av[3], is_tail)
		elif op is _c.BRANCH:
			for alternative in av[1]:
				_check_end_anchors(alternative, is_tail)
		elif op in (_c.MAX_REPEAT, _c.MIN_REPEAT):
			_check_end_anchors(av[2], False)


@lru_cache(maxsize=8192)
def translate(pattern: str, flags: int = 0) -> str:
	"""
	Translate the Python regex *pattern* (with its compile *flags*) to a Rust regex
	with the same meaning for searches with `search()`.

	Raises :class:`Unsupported` if that cannot be guaranteed.
	"""
	if not isinstance(pattern, str):
		raise Unsupported("bytes pattern")
	if flags & _L:
		raise Unsupported("LOCALE")
	try:
		# pathspec has already compiled this regex with `re` (and shown its warnings,
		# e.g. "Possible nested set"): do not repeat them when parsing it again.
		with warnings.catch_warnings():
			warnings.simplefilter("ignore")
			parsed = _p.parse(pattern, flags)
	except re.error as e:  # pragma: no cover
		raise Unsupported(f"invalid regex: {e}") from e
	state = parsed.state
	all_flags = state.flags | flags
	if all_flags & _I or _uses_local_ignorecase(parsed.data):
		# Python and Rust fold case differently for some Unicode characters (e.g. in
		# Python "İ" matches (?i)[a-z], and in Rust it does not). pathspec never
		# generates (?i), so the original backend is used to be safe.
		raise Unsupported("IGNORECASE")
	_check_end_anchors(parsed.data, True)
	group_names = {gid: name for name, gid in state.groupdict.items()}
	body = _Emitter(all_flags, group_names).seq(parsed.data, all_flags)
	# `.` and the anchors have already been written according to DOTALL/MULTILINE.
	return body
