"""
Tests for the fast translator (`src/fast.rs`), the patterns that postpone
`re.compile` and the `CheckResult` objects created from Rust.
"""

from __future__ import annotations

import copy
import dataclasses
import gc
import pickle
import random
import re
import sys
import warnings

import pathspec
import pytest
from pathspec.patterns.gitignore.basic import GitIgnoreBasicPattern
from pathspec.patterns.gitignore.spec import GitIgnoreSpecPattern
from pathspec.util import CheckResult

import pathspec_rs
from pathspec_rs._pathspec_rs import Matcher, fast_translate
from pathspec_rs._patterns import LazyBasicPattern, LazySpecPattern

PAIRS = [(GitIgnoreSpecPattern, LazySpecPattern), (GitIgnoreBasicPattern, LazyBasicPattern)]
GLOBS = [
	"foo", "*.py[cod]", "/build/", "**/x", "a/**/b", "a/**", "**", "**/", "*", "*/", "/*", "?", "a?b", "*?",
	"[Bb]in/", "[0-9]*", "[!a-z]", "[^a]b", "[]a]", "[a-]", "[[:alpha:]]", "[a&&b]", "[z]", "\\#x", "a\\*b",
	"a b", "ñandú", "*日本*", "[ñü]x", "[!ñ]", "a+b(c)|d", "$x^", "{a,b}", "!keep", "# c", "", "/", "a.b", "~x~", "a//b",
]
PATHS = [
	"foo", "foo/", "foo\n", "x/foo", "x/foo/y", "a.pyc", "a.py", "build/", "build/a", "x", "a/b", "a/x/y/b", "a/",
	"a?b", "a*b", "a", "ab", "bin/x", "Bin", "7up", "Zed", "#x", "a b", "ñandú/x", "x日本y", "ñx", "üx", "日",
	"a+b(c)|d", "$x^", "{a,b}", "a\nb", "\n", "", "/", "//", "🙂b", "a🙂b", "é", "a.b", "~x~", "[a]", "a&b", "z",
]


@pytest.mark.parametrize("glob", GLOBS)
@pytest.mark.parametrize("orig,lazy", PAIRS)
def test_lazy_pattern_is_equivalent(orig, lazy, glob):
	re.purge()  # no cache, so that `re` repeats its warnings
	with warnings.catch_warnings(record=True) as w1:
		warnings.simplefilter("always")
		a = orig(glob)
	re.purge()
	with warnings.catch_warnings(record=True) as w2:
		warnings.simplefilter("always")
		b = lazy(glob)
	assert [str(w.message) for w in w1] == [str(w.message) for w in w2]
	if b._rust is not None:
		assert b._compiled is None  # not compiled yet
		rust = Matcher([b._rust], [0], [True], False)
		for path in PATHS:
			assert (rust.match_file(path)[0] is True) == (a.regex.search(path) is not None), path
	assert (a.include, a.pattern, a.regex, repr(a), str(a)) == (b.include, b.pattern, b.regex, repr(b), str(b))
	assert a == b and b == a and isinstance(b, orig)
	for clone in (copy.copy(b), copy.deepcopy(b), pickle.loads(pickle.dumps(b))):
		assert clone == a and clone.pattern == a.pattern


@pytest.mark.parametrize("glob", ["[z-a]", "a\\", "[a-\\]]"])
@pytest.mark.parametrize("orig,lazy", PAIRS)
def test_invalid_patterns_raise_the_same(orig, lazy, glob):
	def outcome(cls):
		try:
			return cls(glob).regex
		except Exception as e:  # noqa: BLE001
			return type(e), str(e)
	assert outcome(orig) == outcome(lazy)


@pytest.mark.parametrize("seed", range(4))
def test_fast_translator_never_accepts_unknown_syntax(seed):
	"""If it accepts a regex, whatever it is, it must mean the same as in Python."""
	rng = random.Random(seed)
	pieces = ["^", "$", "a", "b", "/", ".", "[^/]", "[^/]*", "[^/]+", "(?:.+/)?", "(?:/.+)?", "(?:/|$)", "/?$", "*", "+",
			  "?", "{2}", "|", "(", ")", "[ab]", "[a-c]", "[c-a]", "[", "]", "[^a]", "\\.", "\\d", "\\b", "\\n", "\\",
			  "(?P<ps_d>/)", "(?:(?P<ps_d>/)|$)", "ñ", "[ñ]", "\n", " ", "-", "&&", "(?i)"]
	accepted = 0
	for _ in range(60_000):
		src = ("^" if rng.random() < 0.9 else "") + "".join(rng.choice(pieces) for _ in range(rng.randint(1, 5)))
		out = fast_translate(src)
		if out is None:
			continue
		accepted += 1
		with warnings.catch_warnings():
			warnings.simplefilter("error")
			py = re.compile(src)
		rust = Matcher([out], [0], [True], False)
		for path in PATHS:
			assert (rust.match_file(path)[0] is True) == (py.search(path) is not None), (src, path)
	assert accepted > 1_000


def test_check_results_are_real_check_results():
	spec = pathspec_rs.GitIgnoreSpec.from_lines(["*.log", "!keep.log"])
	files = ["a.log", "keep.log", "x", "bad\udcff.log"]
	got = list(spec.check_files(files))
	assert got == list(pathspec.GitIgnoreSpec.from_lines(["*.log", "!keep.log"], backend="simple").check_files(files))
	for r, f in zip(got, files):
		assert type(r) is CheckResult and r.file is f
		assert hash(r) == hash(CheckResult(r.file, r.include, r.index))
		assert gc.is_tracked(r) == gc.is_tracked(CheckResult(r.file, r.include, r.index))
		with pytest.raises(dataclasses.FrozenInstanceError):
			r.file = "x"


def test_check_results_do_not_leak():
	spec = pathspec_rs.GitIgnoreSpec.from_lines(["*.log"])
	name = "folder/" + "unique.log"
	files = [name] * 1000
	for _ in range(20):  # warm up the internal caches of the interpreter
		list(spec.check_files(files))
	gc.collect()
	before = sys.getrefcount(name), sys.getrefcount(CheckResult)
	for _ in range(20):
		list(spec.check_files(files))
	gc.collect()
	assert (sys.getrefcount(name), sys.getrefcount(CheckResult)) == before


def test_other_backends_keep_the_original_patterns():
	spec = pathspec_rs.GitIgnoreSpec.from_lines(["a"], backend="simple")
	assert type(spec.patterns[0]) is GitIgnoreSpecPattern
	assert list(pathspec_rs.GitIgnoreSpec.from_lines("gitignore", ["a"]).match_files(["a", "b"])) == ["a"]
