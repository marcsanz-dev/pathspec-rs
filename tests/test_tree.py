"""
Tests for the directory walk: the results of `match_tree_files()`, `check_tree_files()`
and `match_tree_entries()` must be the same as pathspec's, in the same order and with the
same exceptions.
"""

from __future__ import annotations

import os
import random
import subprocess
import sys
from pathlib import Path
from stat import FILE_ATTRIBUTE_REPARSE_POINT, S_ISREG

import pathspec
import pytest
from pathspec.util import TreeEntry

import pathspec_rs
from pathspec_rs import _walk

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


STAT_FIELDS = [name for name in dir(os.stat_result) if name.startswith("st_")]


def stat_fields(stat: os.stat_result) -> tuple:
	"""
	Every field. The access time is only compared for regular files: walking changes it
	for directories (they are listed) and links (they are followed).
	"""
	assert type(stat) is os.stat_result
	regular = S_ISREG(stat.st_mode)
	hidden = tuple(getattr(stat, name) for name in STAT_FIELDS if regular or "atime" not in name)
	return (tuple(stat)[:7], hidden, [type(value) for value in hidden])


def plain(item):
	"""A result as something that can be compared."""
	if isinstance(item, str):
		return item
	if isinstance(item, TreeEntry):
		assert type(item) is TreeEntry
		return (item.path, item.name, stat_fields(item.stat(False)), stat_fields(item.stat(True)))
	return (item.file, item.include, item.index)


def collect(iterator_factory):
	"""Everything that comes out, and the exception that ends it, if any."""
	out = []
	try:
		for item in iterator_factory():
			out.append(plain(item))
	except Exception as e:  # noqa: BLE001
		out.append((type(e).__name__, str(e)))
	return out


def settle(root) -> None:
	"""
	NTFS updates the dates in directory listings late, when each file is opened. Until
	then, two consecutive walks (also of pathspec) can give different dates.
	"""
	if not WINDOWS or not isinstance(root, (str, Path)) or not os.path.isdir(root):
		return
	os.stat(root)
	for entry in list(os.scandir(root)):
		# Not os.walk(): it follows junctions, and never ends if there is a cycle.
		if entry.stat(follow_symlinks=False).st_file_attributes & FILE_ATTRIBUTE_REPARSE_POINT:
			continue
		os.stat(entry.path)
		if entry.is_dir():
			settle(entry.path)


def compare(root, lines=LINES, *, follow=(None, True, False)) -> list:
	"""Compare every method and option. Returns the files that pathspec finds."""
	files: list = []
	settle(root)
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
					("match_tree_files", {}), ("match_tree_files", {"negate": True}),
					("match_tree_entries", {}), ("match_tree_entries", {"negate": True}), ("check_tree_files", {}),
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


def test_file_metadata(tmp_path):
	write(tmp_path, "a.log", "tool.exe", "read_only.txt", "old.txt", "future.txt", "very_old.txt", "d/link.txt")
	with open(tmp_path / "big.bin", "wb") as f:
		if WINDOWS:  # a file with holes, as on other systems: it does not take up space
			subprocess.run(["fsutil", "sparse", "setflag", f.name], check=False, capture_output=True)
		f.truncate(5 * 2**30)
		size = f.seek(0, os.SEEK_END)
	os.utime(tmp_path / "a.log", ns=(1_700_000_000_123_456_700, 1_600_000_000_987_654_300))
	os.utime(tmp_path / "old.txt", (1, 1))
	os.utime(tmp_path / "future.txt", (7_000_000_000, 7_000_000_000))
	os.utime(tmp_path / "very_old.txt", (-1_000_000_000.5, -1_000_000_000.5))
	os.link(tmp_path / "a.log", tmp_path / "d" / "hard.log")
	os.chmod(tmp_path / "read_only.txt", 0o444)
	os.chmod(tmp_path / "tool.exe", 0o755)
	compare(tmp_path)
	spec = pathspec_rs.GitIgnoreSpec.from_lines(["*.bin", "d"])
	big, folder = sorted(spec.match_tree_entries(tmp_path), key=lambda e: e.path)[:2]
	assert (big.stat().st_size, big.is_file(), big.is_dir()) == (size, True, False)
	assert (folder.name, folder.is_dir()) == ("d", True)
	os.chmod(tmp_path / "read_only.txt", 0o644)


def test_our_stat_results_are_used():
	"""If this fails, `match_tree_entries()` works, but with the speed of pathspec."""
	assert _walk.stats_are_exact()


def test_if_stat_results_were_different(tmp_path, monkeypatch):
	write(tmp_path, "a.log", "d/b.log")
	monkeypatch.setattr(_walk, "stats_are_exact", lambda: False)
	monkeypatch.setattr(_walk, "Walker", None)
	spec = pathspec_rs.GitIgnoreSpec.from_lines(LINES)
	assert sorted(e.name for e in spec.match_tree_entries(tmp_path)) == ["a.log", "b.log"]


def test_directory_that_can_only_be_listed(tmp_path):
	"""The names can be read, but not the metadata: `on_error` is called for each one."""
	if WINDOWS or os.geteuid() == 0:
		pytest.skip("permissions do not apply here")
	write(tmp_path, "a.log", "d/x.log", "d/y.log", "z.log")
	os.chmod(tmp_path / "d", 0o400)
	errors: list = []
	try:
		compare(tmp_path)
		spec = pathspec_rs.GitIgnoreSpec.from_lines(LINES)
		names = {e.name for e in spec.match_tree_entries(tmp_path, errors.append)}
	finally:
		os.chmod(tmp_path / "d", 0o700)
	assert names == {"a.log", "z.log"}
	assert [type(e) for e in errors] == [PermissionError] * 2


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


@pytest.fixture
def no_help(monkeypatch):
	"""Makes it an error to ask Python (that is, pathspec) to resolve anything."""
	def fail(*args):
		raise AssertionError(f"left to Python: {args}")
	monkeypatch.setattr(_walk.TreeWalk, "_entry", fail)
	monkeypatch.setattr(_walk.TreeWalk, "_by_pathspec", fail)


def like_pnpm(root: Path, link) -> None:
	"""The shape of a `node_modules` made by pnpm: packages that link to each other."""
	store = root / "node_modules" / ".pnpm"
	for i in range(12):
		write(store, f"p{i}/node_modules/p{i}/index.js", f"p{i}/node_modules/p{i}/lib/a.log")
	for i in range(12):
		for j in (2 * i + 1, 2 * i + 2):
			if j < 12:
				link(store / f"p{j}" / "node_modules" / f"p{j}", store / f"p{i}" / "node_modules" / f"p{j}")
		link(store / f"p{i}" / "node_modules" / f"p{i}", root / "node_modules" / f"p{i}")


def test_links_do_not_need_pathspec(tmp_path, no_help):
	if not can_symlink(tmp_path):
		pytest.skip("cannot create symbolic links here")
	root = tmp_path / "root"
	like_pnpm(root, lambda target, link: os.symlink(target, link, target_is_directory=True))
	write(root, "a.log", "d/b.txt")
	os.symlink(root / "a.log", root / "d" / "file.log")
	if not WINDOWS:
		os.symlink("missing", root / "d" / "broken.log")
	spec = pathspec_rs.GitIgnoreSpec.from_lines(LINES)
	theirs = pathspec.GitIgnoreSpec.from_lines(LINES, backend="simple")
	assert len(list(spec.match_tree_files(root))) > 24
	for negate in (False, True):
		assert list(spec.match_tree_files(root, negate=negate)) == list(theirs.match_tree_files(root, negate=negate))
	assert list(spec.check_tree_files(root)) == list(theirs.check_tree_files(root))


@pytest.mark.skipif(not WINDOWS, reason="junctions only exist on Windows")
def test_junctions_do_not_need_pathspec(tmp_path, no_help):
	root = tmp_path / "root"
	like_pnpm(root, junction)
	theirs = pathspec.GitIgnoreSpec.from_lines(LINES, backend="simple")
	ours = list(pathspec_rs.GitIgnoreSpec.from_lines(LINES).match_tree_files(root))
	assert len(ours) > 24
	assert ours == list(theirs.match_tree_files(root))


@pytest.mark.skipif(not WINDOWS, reason="only exist on Windows")
def test_other_reparse_points(no_help):
	"""The aliases of the applications of the Store: neither links nor normal files."""
	folder = Path(os.environ.get("LOCALAPPDATA", "missing")) / "Microsoft" / "WindowsApps"
	if not folder.is_dir() or not any(e.stat(follow_symlinks=False).st_reparse_tag for e in os.scandir(folder)):
		pytest.skip("there are none here")
	theirs = pathspec.GitIgnoreSpec.from_lines(["*.exe"], backend="simple")
	ours = pathspec_rs.GitIgnoreSpec.from_lines(["*.exe"])
	assert list(ours.check_tree_files(folder)) == list(theirs.check_tree_files(folder))


def test_links_inside_links(tmp_path):
	"""A cycle that only closes after several links, with the paths of the error."""
	if not can_symlink(tmp_path):
		pytest.skip("cannot create symbolic links here")
	root = tmp_path / "root"
	write(root, "one/x/a.log")
	write(tmp_path, "two/y/b.log", "three/z/c.log")
	os.symlink(tmp_path / "two", root / "one" / "x" / "to_two", target_is_directory=True)
	os.symlink(tmp_path / "three", tmp_path / "two" / "y" / "to_three", target_is_directory=True)
	compare(root)
	os.symlink(root / "one", tmp_path / "three" / "z" / "to_one", target_is_directory=True)
	name, text = compare(root, follow=(True,))[-1]
	assert name == "RecursionError" and "to_one" in text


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


def test_long_paths_do_not_need_pathspec(tmp_path, no_help):
	"""On Windows, only where they are enabled (they are on GitHub)."""
	folder = os.path.join(tmp_path, *("d" * 50 for _ in range(6)))
	try:
		os.makedirs(folder)
	except OSError:
		pytest.skip("long paths are not enabled")
	Path(folder, "x.log").write_bytes(b"")
	assert len(list(pathspec_rs.GitIgnoreSpec.from_lines(LINES).match_tree_files(tmp_path))) == 1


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


def test_subclass_with_its_own_methods(tmp_path):
	class Loud(pathspec_rs.GitIgnoreSpec):
		def match_files(self, files, separators=None, *, negate=None):
			return (f.upper() for f in super().match_files(files, separators, negate=negate))

		def match_entries(self, entries, separators=None, *, negate=None):
			return (e.name.upper() for e in super().match_entries(entries, separators, negate=negate))
	write(tmp_path, "a.log")
	assert list(Loud.from_lines(LINES).match_tree_files(tmp_path)) == ["A.LOG"]
	assert list(Loud.from_lines(LINES).match_tree_entries(tmp_path)) == ["A.LOG"]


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
