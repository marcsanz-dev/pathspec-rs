"""
Tests for the directory walk: the results of `match_tree_files()` and
`check_tree_files()` must be the same as pathspec's, in the same order and with the
same exceptions.
"""

from __future__ import annotations

import os
import random
import sys
from pathlib import Path

import pathspec
import pytest

import pathspec_rs

LINES = ["*.log", "!keep.log", "build/", "/root.txt", "**/tmp/**", "ñ*"]
WINDOWS = sys.platform == "win32"


def can_symlink(tmp: Path) -> bool:
	try:
		os.symlink("target", tmp / "probe-link")
	except (OSError, NotImplementedError):
		return False
	os.unlink(tmp / "probe-link")
	return True


def junction(target: Path, link: Path) -> None:
	import _winapi
	_winapi.CreateJunction(str(target), str(link))


def write(root: Path, *files: str) -> None:
	for name in files:
		(root / name).parent.mkdir(parents=True, exist_ok=True)
		(root / name).write_bytes(b"")


def collect(iterator_factory):
	"""Everything that comes out, and the exception that ends it, if any."""
	out = []
	try:
		for item in iterator_factory():
			out.append(item if isinstance(item, str) else (item.file, item.include, item.index))
	except Exception as e:  # noqa: BLE001
		out.append((type(e).__name__, str(e)))
	return out


def compare(root, lines=LINES, *, follow=(None, True, False)) -> list:
	"""Compare every method and option. Returns the files that pathspec finds."""
	files: list = []
	for threads in (1, 8):
		pathspec_rs.set_walk_threads(threads)
		for ours, theirs in (
			(pathspec_rs.GitIgnoreSpec.from_lines(lines), pathspec.GitIgnoreSpec.from_lines(lines, backend="simple")),
			(pathspec_rs.PathSpec.from_lines("gitignore", lines),
			 pathspec.PathSpec.from_lines("gitignore", lines, backend="simple")),
		):
			assert isinstance(ours._backend, pathspec_rs.RustBackend)
			for f in follow:
				errors: dict = {"ours": [], "theirs": []}
				for method, kw in (
					("match_tree_files", {}), ("match_tree_files", {"negate": True}), ("check_tree_files", {}),
				):
					a = collect(lambda: getattr(ours, method)(root, errors["ours"].append, f, **kw))
					b = collect(lambda: getattr(theirs, method)(root, errors["theirs"].append, f, **kw))
					assert a == b, (method, kw, f, threads)
				assert [str(e) for e in errors["ours"]] == [str(e) for e in errors["theirs"]]
				files = b
	return files


@pytest.fixture(autouse=True)
def restore_threads():
	yield
	pathspec_rs.set_walk_threads(0)


def test_number_of_threads():
	assert 1 <= pathspec_rs.get_walk_threads() <= 8  # automatic
	pathspec_rs.set_walk_threads(3)
	assert pathspec_rs.get_walk_threads() == 3


def test_plain_tree(tmp_path):
	write(tmp_path, "a.log", "keep.log", "root.txt", "z.py", "src/a.log", "src/build/x/y.py", "src/tmp/q/w.c",
		  "b/c/d/e/f/g.txt", "ñandú/ñ.txt", "日本/🙂.log", ".hidden/.x", "a b/c d.log", "[x]/{y}.log")
	(tmp_path / "empty" / "inside").mkdir(parents=True)
	assert len(compare(tmp_path)) == 13
	assert len(compare(str(tmp_path) + os.sep)) == 13


def test_other_ways_to_give_the_root(tmp_path, monkeypatch):
	write(tmp_path, "a.log", "d/b.log", "d/e/c.txt")
	monkeypatch.chdir(tmp_path)
	for root in (".", "", "d", "d/..", Path("d"), tmp_path / "d" / "e", os.fsencode(tmp_path), None, 3):
		compare(root)


def test_missing_root_and_file_as_root(tmp_path):
	write(tmp_path, "file.log")
	assert compare(tmp_path / "missing")[0][0] == "FileNotFoundError"
	assert compare(tmp_path / "file.log")[0][0] in ("NotADirectoryError", "FileNotFoundError")


def test_bad_on_error(tmp_path):
	spec = pathspec_rs.GitIgnoreSpec.from_lines(LINES)
	theirs = pathspec.GitIgnoreSpec.from_lines(LINES, backend="simple")
	iterator = spec.match_tree_files(tmp_path, on_error="x")  # nothing happens until it is used
	assert collect(lambda: iterator) == collect(lambda: theirs.match_tree_files(tmp_path, on_error="x"))


def test_symlinks(tmp_path):
	if not can_symlink(tmp_path):
		pytest.skip("cannot create symbolic links here")
	root = tmp_path / "root"
	write(root, "real/a.log", "real/sub/b.txt", "real/build/c", "z.txt", "bin/tool.py")
	write(tmp_path, "outside/o.log", "outside/deep/p.txt")
	os.symlink(root / "real", root / "link_dir", target_is_directory=True)
	os.symlink(tmp_path / "outside", root / "link_out", target_is_directory=True)
	os.symlink(root / "z.txt", root / "link_file.log")
	os.symlink(root / "missing", root / "broken.log")
	for i in range(5):
		os.symlink(root / "bin" / "tool.py", root / "bin" / f"l{i}.log")
	# A link inside a linked directory, with plain folders in between.
	os.symlink(root / "bin", tmp_path / "outside" / "deep" / "again", target_is_directory=True)
	files = compare(root)
	assert any("link_file.log" in f[0] for f in files)


def test_link_cycles_raise_the_same(tmp_path):
	if not can_symlink(tmp_path):
		pytest.skip("cannot create symbolic links here")
	root = tmp_path / "root"
	write(root, "a/one.log", "a/b/two.log", "c/three.log")
	os.symlink(root / "a", root / "a" / "b" / "up", target_is_directory=True)
	assert compare(root, follow=(True,))[-1][0] == "RecursionError"
	os.unlink(root / "a" / "b" / "up")
	# The cycle is only closed by a plain directory below the link.
	os.symlink(tmp_path, root / "a" / "b" / "above", target_is_directory=True)
	assert compare(root, follow=(True,))[-1][0] == "RecursionError"
	os.unlink(root / "a" / "b" / "above")
	os.symlink("self", root / "self")
	compare(root)


def test_unreadable_directory(tmp_path):
	if WINDOWS or os.geteuid() == 0:
		pytest.skip("permissions do not apply here")
	write(tmp_path, "a/x.log", "b/y.log", "c/z.log")
	os.chmod(tmp_path / "b", 0)
	try:
		assert compare(tmp_path)[-1][0] == "PermissionError"
	finally:
		os.chmod(tmp_path / "b", 0o700)


@pytest.mark.skipif(sys.platform != "linux", reason="needs a file system that accepts any bytes")
def test_names_that_are_not_utf8(tmp_path):
	root = os.fsencode(tmp_path)
	for name in (b"bad\xff.log", b"dir\xfe/in.log", b"dir\xfe/sub/in.txt", b"ok/bad\xfd.txt", b"back\\slash.log"):
		full = os.path.join(root, name)
		os.makedirs(os.path.dirname(full), exist_ok=True)
		open(full, "wb").close()
	assert len(compare(tmp_path)) == 5


@pytest.mark.skipif(WINDOWS, reason="no FIFOs")
def test_special_files_are_ignored(tmp_path):
	write(tmp_path, "a.log")
	os.mkfifo(tmp_path / "pipe.log")
	assert [f[0] for f in compare(tmp_path)] == ["a.log"]


@pytest.mark.skipif(not WINDOWS, reason="junctions only exist on Windows")
def test_junctions(tmp_path):
	root = tmp_path / "root"
	write(root, "real/a.log", "real/sub/b.txt", "z.txt")
	junction(root / "real", root / "junction")
	compare(root)
	junction(root, root / "real" / "sub" / "cycle")
	assert compare(root)[-1][0] == "RecursionError"


def test_long_paths(tmp_path):
	deep = tmp_path
	made = 0
	for i in range(12):
		deep = deep / f"{i:02}-{'d' * 25}"
		try:
			deep.mkdir()
			(deep / "f.log").write_bytes(b"")
		except OSError:  # Windows without long paths
			break
		made += 1
	assert made > 1
	compare(tmp_path)


def test_first_results_do_not_need_the_whole_tree(tmp_path):
	for i in range(300):
		write(tmp_path, f"d{i:03}/a/b/x.log")
	spec = pathspec_rs.GitIgnoreSpec.from_lines(LINES)
	iterator = spec.match_tree_files(tmp_path)
	assert next(iterator).endswith("x.log")
	# What has not been read yet is seen as it is when its turn comes.
	write(tmp_path, "d299/a/b/late.log")
	assert any(f.endswith("late.log") for f in iterator)


def test_deleting_the_results_while_walking(tmp_path):
	write(tmp_path, *(f"d{i % 30}/s{i % 7}/{i}.log" for i in range(600)))
	for f in pathspec_rs.GitIgnoreSpec.from_lines(LINES).match_tree_files(tmp_path):
		os.unlink(tmp_path / f)
	assert not [f for _, _, files in os.walk(tmp_path) for f in files]


def test_subclass_with_its_own_match_files(tmp_path):
	class Loud(pathspec_rs.GitIgnoreSpec):
		def match_files(self, files, separators=None, *, negate=None):
			return (f.upper() for f in super().match_files(files, separators, negate=negate))
	write(tmp_path, "a.log")
	assert list(Loud.from_lines(LINES).match_tree_files(tmp_path)) == ["A.LOG"]


@pytest.mark.parametrize("seed", range(12))
def test_random_trees(tmp_path, seed):
	rng = random.Random(seed)
	names = ["a", "b.log", "build", "tmp", "keep.log", "ñ", "x y", "root.txt", "日本.log", "src", ".git", "z.py"]
	links = can_symlink(tmp_path)
	root = tmp_path / "root"
	root.mkdir()
	dirs = [root]
	for _ in range(rng.randint(20, 120)):
		parent = rng.choice(dirs)
		path = parent / (rng.choice(names) + rng.choice(["", "", str(rng.randint(0, 9))]))
		if os.path.lexists(path) or len(path.relative_to(root).parts) > 6:
			continue
		kind = rng.random()
		if kind < 0.35:
			path.mkdir()
			dirs.append(path)
		elif kind < 0.9 or seed % 3 == 0:
			path.write_bytes(b"")
		elif links:
			target = rng.choice([rng.choice(dirs), path.parent / "missing", root / "root.txt"])
			os.symlink(target, path, target_is_directory=target.is_dir())
		elif WINDOWS:
			junction(rng.choice(dirs), path)
	compare(root)
