"""
Kinds of paths, given one by one or in a list: they must give the same as pathspec, and
none of the reasonable ones may need its code.
"""

from __future__ import annotations

import os
import re
from pathlib import Path, PurePosixPath, PureWindowsPath

import pathspec
import pytest
from pathspec.patterns.gitignore.spec import GitIgnoreSpecPattern

import pathspec_rs

LINES = ["*.log", "!keep.log", "build/", "/root.txt", "x[!a]z", "?.c", "ñ*"]
PATHS = [
	"a.log", "keep.log", "d/keep.log", "build/x", "a/build/b/c.txt", "root.txt", "./root.txt", "/root.txt", "d/root.txt",
	"", ".", "/", "./", "a\\b.log", "build\\x", "ñu", "日本/🙂.log", "xbz", "xaz", "a.c",
	# Names that are not UTF-8, as Python gives them on Linux.
	"bad\udcff.log", "x\udcffz", "\udcff.c", "x\udcff\udcfez", "d\udc80/build/f", "\ud800", "x\ue000z",
]


class PathLike:
	def __init__(self, path):
		self.path = path

	def __fspath__(self):
		if isinstance(self.path, BaseException):
			raise self.path
		return self.path


class Text(str):
	pass


def specs(lines=LINES):
	yield pathspec_rs.GitIgnoreSpec.from_lines(lines), pathspec.GitIgnoreSpec.from_lines(lines, backend="simple")
	yield (pathspec_rs.PathSpec.from_lines("gitignore", lines),
		   pathspec.PathSpec.from_lines("gitignore", lines, backend="simple"))


def outcome(function):
	try:
		return function()
	except Exception as e:  # noqa: BLE001
		return type(e), str(e)


def compare(paths, lines=LINES):
	for ours, theirs in specs(lines):
		for seps in (None, (), ["\\"], ["b", "\\"]):
			for path in paths:
				for method in ("match_file", "check_file"):
					a, b = (outcome(lambda: getattr(s, method)(path, seps)) for s in (ours, theirs))
					assert a == b and type(a) is type(b), (method, path, seps)
			for method in ("match_files", "check_files"):
				a, b = (outcome(lambda: list(getattr(s, method)(paths, seps))) for s in (ours, theirs))
				assert a == b, (method, seps)


@pytest.fixture
def no_help(monkeypatch):
	monkeypatch.setattr(pathspec_rs.RustBackend, "simple", None)


@pytest.mark.parametrize("kind", [str, Path, PurePosixPath, PureWindowsPath, PathLike])
def test_no_path_needs_pathspec(kind, no_help):
	compare([kind(path) for path in PATHS])


def test_odd_objects():
	compare([Text("a.log"), Text("b"), os.fsencode("a.log"), PathLike(b"a.log"), PathLike(Text("a.log"))])
	for bad in (3, None, PathLike(3), PathLike(ValueError("no"))):
		compare([bad])
		compare(["a.log", bad, "b.log"])


def test_interruptions_are_not_lost():
	spec = pathspec_rs.GitIgnoreSpec.from_lines(LINES)
	for call in (spec.match_file, spec.check_file, lambda p: list(spec.match_files([p]))):
		with pytest.raises(KeyboardInterrupt):
			call(PathLike(KeyboardInterrupt()))


def test_patterns_that_mention_the_stand_in():
	"""Rust uses U+E000 in place of surrogates; here a pattern can tell them apart."""
	for line in ("x\ue000z", "x[\ue000]z", "x[!\ue000]z", "x[\ue000-\uffff]z", "x[a-\ue000]z"):
		compare(["x\udcffz", "x\ue000z", "xbz"], [line])


def test_surrogates_and_character_classes():
	for regex in (r"x\wz", r"x\Wz", r"x\sz", r"x\Dz", "x.z", "x[^b]z", "x[a-\uffff]z", "x[\ud000-\uf000]z", "x[^\ud000-\uf000]z"):
		patterns = [pathspec.RegexPattern(re.compile(regex), include=True)]
		ours, theirs = pathspec_rs.PathSpec(patterns), pathspec.PathSpec(patterns, backend="simple")
		assert isinstance(ours._backend, pathspec_rs.RustBackend)
		for path in ("x\udcffz", "x\ud800z", "x\ue000z", "xbz", "x z", "x\ud7ffz"):
			assert ours.match_file(path) == theirs.match_file(path), (regex, path)


def test_subclass_of_the_pattern():
	class Custom(GitIgnoreSpecPattern):
		def match_file(self, file):
			return None
	patterns = [Custom("*.log")]
	ours, theirs = pathspec_rs.GitIgnoreSpec(patterns), pathspec.GitIgnoreSpec(patterns)
	assert not isinstance(ours._backend, pathspec_rs.RustBackend)
	assert ours.match_file("a.log") == theirs.match_file("a.log")
