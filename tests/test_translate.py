"""
Tests del traductor de regex Python -> Rust y de regresión del backend.

Cada regex se compara directamente: `re.search()` de Python frente al
`Matcher` de Rust, sobre una batería de textos.
"""

from __future__ import annotations

import re
import sys
import time

import pathspec
import pytest

import pathspec_rs
from pathspec_rs import Unsupported, translate
from pathspec_rs._pathspec_rs import Matcher

TEXTS = [
	"", "a", "A", "ab", "abc", "a/b", "a/b/c", "/", "//", "a\n", "a\nb", "\n", "\r", "a\r\n",
	"[", "]", "[]", "[:alpha:]", ":", "&", "&&", "--", "~~", "-", "~", "a-b", "a&b", "x~y",
	"1", "٣", "١٢", "_", " ", "\t", "\x1c", "\x85", "\xa0", "\u2028", "\u3000", "é", "É", "ß",
	"ẞ", "ſ", "s", "S", "K", "k", "\u212a", "İ", "ı", "i", "日本", "🙂", "a.b", "a+b", "$", "^",
	"\\", "x\\y", "foo.pyc", "dir/foo.pyc", "dir/", "build/x", "a" * 50,
]

REGEXES = [
	r"a", r"^a", r"a$", r"^a$", r"\Aa\Z", r"a\Z", r"^$", r"$", r"a|b", r"(a|b)c", r"a*", r"a+?b",
	r"a{2}", r"a{2,}", r"a{1,3}?", r".", r".+", r"(?s).", r"(?s)a.b", r"(?m)^b", r"(?m)a$",
	r"[a-c]", r"[^a]", r"[[]", r"[]]", r"[]a]", r"[^]]", r"[\]]", r"[[:alpha:]]", r"[a&&b]",
	r"[a~~b]", r"[&]", r"[~]", r"[-]", r"[a-]", r"[\-a]", r"[+--]", r"\d", r"\D",
	r"\w", r"\W", r"\s", r"\S", r"[\d_]", r"[^\s/]", r"[\w-]+", 
	r"(?P<ps_d>/)", r"^(?:.+/)?foo(?:(?P<ps_d>/)|$)",
	r"\.pyc$", r"\$", r"\^", r"\\", r"\n", r"\t", r"\x41", r"\u00e9", r"\U0001F642", r"日本",
	r"(?x) a  b # comentario", r"a{0}", r"(?:)", r"", r"(a)(b)?", r"(?a)\w", r"(?a)\d+",
]

UNSUPPORTED = [r"a$\n", r"(?:a$)?b", r"(a|b$)c", r"(?:$)*", r"(?=a)", r"(?!a)", r"(?<=a)b", r"(?<!a)b", r"(a)\1", r"(?P<x>a)(?P=x)",
			   r"\b", r"\B", r"(a)?(?(1)b|c)", r"(?a)(?i)k", r"(?i)k", r"(?i)ß", r"(?i)[a-z]", r"(?i:A)b", r"a(?i:b)", r"(?:(?i:a))*"]

if sys.version_info >= (3, 11):  # sintaxis nueva de Python 3.11
	UNSUPPORTED += [r"(?>a)", r"a*+"]


@pytest.mark.parametrize("regex", REGEXES)
def test_translate_matches_python(regex):
	compiled = re.compile(regex)
	rust = Matcher([translate(compiled.pattern, compiled.flags)], [0], [True], False)
	for text in TEXTS:
		expected = compiled.search(text) is not None
		got = rust.match_file(text) == (True, 0)
		assert got == expected, f"regex={regex!r} text={text!r} python={expected} rust={got}"


@pytest.mark.parametrize("regex", UNSUPPORTED)
def test_unsupported_raises(regex):
	compiled = re.compile(regex)
	with pytest.raises(Unsupported):
		translate(compiled.pattern, compiled.flags)


def test_dir_group_capture_matches_python():
	"""El grupo ps_d (directorio) debe capturarse igual que en Python."""
	lines = ["foo/", "bar", "!baz/", "*.log", "a/**/b/"]
	paths = ["foo/", "foo/x", "x/foo/y", "bar/", "bar", "baz/a", "a.log/", "a.log", "a/b/", "a/x/b/c"]
	orig = pathspec.GitIgnoreSpec.from_lines(lines, backend="simple")
	mine = pathspec_rs.GitIgnoreSpec.from_lines(lines)
	assert isinstance(mine._backend, pathspec_rs.RustBackend)
	assert [(r.include, r.index) for r in orig.check_files(paths)] == [(r.include, r.index) for r in mine.check_files(paths)]


def test_custom_regex_pattern_falls_back_safely():
	"""
	Un patrón con lookahead no se puede traducir: pathspec-rs delega en el
	backend por defecto de pathspec y debe comportarse EXACTAMENTE igual que
	pathspec original (si re2 está instalado, ambos fallan igual; si no, ambos
	usan el backend simple).
	"""
	from pathspec.pattern import RegexPattern

	def make(cls):
		try:
			return cls([RegexPattern(re.compile(r"^(?!keep).*\.log$"), include=True)]), None
		except Exception as e:  # noqa: BLE001
			return None, type(e)

	orig, err_o = make(pathspec.PathSpec)
	mine, err_m = make(pathspec_rs.PathSpec)
	assert err_o == err_m
	if orig is not None:
		assert not isinstance(mine._backend, pathspec_rs.RustBackend)
		files = ["a.log", "keep.log", "b.txt"]
		assert list(mine.match_files(files)) == list(orig.match_files(files)) == ["a.log"]
	# Con el backend simple forzado como respaldo, debe funcionar siempre.
	spec = pathspec.PathSpec([RegexPattern(re.compile(r"^(?!keep).*\.log$"), include=True)],
							 _test_backend_factory=pathspec_rs.pathspec_backend)
	assert list(spec.match_files(["a.log", "keep.log"])) == ["a.log"]


def test_redos_pattern_is_fast():
	"""
	Regresión: con este patrón (test "exponential" de git, t3070) el motor `re`
	de Python tarda un tiempo exponencial. El de Rust es lineal.
	"""
	spec = pathspec_rs.GitIgnoreSpec.from_lines(["*a*a*a*a*a*a*a*a*a*a*a*a*a*a*a*a"])
	assert isinstance(spec._backend, pathspec_rs.RustBackend)
	t0 = time.perf_counter()
	assert not spec.match_file("aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaab")
	assert time.perf_counter() - t0 < 0.5


def test_parallel_and_serial_agree():
	lines = ["*.pyc", "!keep.pyc", "build/", "/root", "**/tmp/*.txt"]
	paths = [f"d{i % 7}/{'build/' if i % 5 == 0 else ''}f{i}.{('pyc', 'txt', 'py')[i % 3]}" for i in range(50_000)]
	paths += ["keep.pyc", "root", "x/root", "a/tmp/b.txt"]
	spec = pathspec_rs.GitIgnoreSpec.from_lines(lines)
	old = pathspec_rs.get_parallel_min()
	try:
		pathspec_rs.set_parallel_min(10**12)
		serial = [(r.file, r.include, r.index) for r in spec.check_files(paths)]
		pathspec_rs.set_parallel_min(0)
		parallel = [(r.file, r.include, r.index) for r in spec.check_files(paths)]
	finally:
		pathspec_rs.set_parallel_min(old)
	assert serial == parallel


def test_isinstance_and_equality():
	a = pathspec_rs.GitIgnoreSpec.from_lines(["*.log"])
	b = pathspec.GitIgnoreSpec.from_lines(["*.log"])
	assert isinstance(a, pathspec.GitIgnoreSpec)
	assert isinstance(a, pathspec.PathSpec)
	assert a == b
	combined = a + pathspec_rs.GitIgnoreSpec.from_lines(["!keep.log"])
	assert isinstance(combined, pathspec_rs.GitIgnoreSpec)
	assert list(combined.match_files(["a.log", "keep.log"])) == ["a.log"]
