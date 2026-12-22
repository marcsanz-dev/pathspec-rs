"""
The Python side of the directory walk (see `src/walk.rs`).

Rust walks plain directories and files on its own. When it finds anything else it
stops there and says so, and this module resolves that entry the way
`pathspec.util.iter_tree_files()` or `iter_tree_entries()` do, using a real `os.DirEntry`.
"""

from __future__ import annotations

import os
from collections.abc import Callable, Iterable, Iterator
from functools import lru_cache
from typing import Any, Optional

from pathspec import util

from ._pathspec_rs import Walker, directory_stats

MATCH, NEGATE, CHECK, MATCH_ENTRIES, NEGATE_ENTRIES = range(5)


@lru_cache(maxsize=None)
def stats_are_exact() -> bool:
	"""
	Are the `os.stat_result` objects made by Rust identical to Python's? A new version
	of Python could add fields or change them; then the entries are left to pathspec.
	"""
	directory = os.path.dirname(os.path.abspath(__file__))
	names = [n for n in dir(os.stat_result) if n.startswith("st_") and "atime" not in n]
	try:
		ours = directory_stats(directory)
		with os.scandir(directory) as entries:
			theirs = {e.name: e.stat(follow_symlinks=False) for e in entries if not e.is_symlink()}
		return any(theirs) and all(
			getattr(ours[name], field) == getattr(stat, field)
			for name, stat in theirs.items() for field in names)
	except Exception:  # noqa: BLE001 - whatever it is, there is another way
		return False


def is_utf8(path: Any) -> bool:
	"""Can Rust receive this path? (It has to be a str without surrogates.)"""
	try:
		return type(path) is str and path.encode("utf-8") is not None
	except UnicodeEncodeError:
		return False


class TreeWalk:
	"""
	One call to `match_tree_files()`, `check_tree_files()` or `match_tree_entries()`.

	*filter_files* does the same job (match, negate or check) for the files or entries
	that Python has to find.
	"""

	def __init__(
		self,
		matcher: Any,
		mode: int,
		root: str,
		on_error: Optional[Callable[[OSError], None]],
		follow_links: bool,
		filter_files: Callable[[Iterable[str]], Iterator],
	) -> None:
		self.matcher = matcher
		self.mode = mode
		self.entries = mode in (MATCH_ENTRIES, NEGATE_ENTRIES)
		self.result_type = util.TreeEntry if self.entries else util.CheckResult
		self.root = root
		self.on_error = on_error
		self.follow_links = follow_links
		self.filter_files = filter_files

	def walk(self, start: str = "", memo: Optional[dict[str, str]] = None) -> Iterator:
		"""
		Walk the directory *start* (relative to the root). *memo* maps the real path
		of each directory above it to its relative path. It is empty for the root:
		a cycle can only be closed by a link, and each followed link is walked by a
		new call.
		"""
		memo = memo or {}
		real = os.path.realpath(os.path.join(self.root, start))
		if real in memo:
			raise util.RecursionError(real_path=real, first_path=memo[real], second_path=start)
		if not (is_utf8(real) and is_utf8(start)):
			yield from self._by_pathspec(start, memo)
			return
		walker = Walker(self.matcher, self.root, self.mode, start, real, list(memo.items()))
		listed, listing = None, {}
		while (batch := walker.next_batch(self.result_type)) is not None:
			files, special = batch
			yield from files
			if special is None:
				continue
			kind, *args = special
			if kind == "cycle":
				raise util.RecursionError(*args)
			directory = args[0]
			above = self._ancestors(directory, start, real, memo)
			if kind == "directory":
				above.popitem()  # pathspec adds the directory itself
				yield from self._by_pathspec(directory, above)
				continue
			if directory != listed:
				# Links tend to come together (node_modules/.bin): list only once.
				with os.scandir(os.path.join(self.root, directory)) as entries:
					listing = {entry.name: entry for entry in entries}
				listed = directory
			entry = listing.get(args[1])
			if entry is not None:  # it may have been deleted in the meantime
				yield from self._entry(entry, os.path.join(directory, entry.name), above)

	def _entry(self, entry: os.DirEntry, path: str, memo: dict[str, str]) -> Iterator:
		"""
		The body of the loops of `pathspec.util._iter_tree_files_next()` and
		`_iter_tree_entries_next()`.
		"""
		if self.entries:
			try:
				lstat = entry.stat(follow_symlinks=False)
				stat = entry.stat() if entry.is_symlink() else lstat
			except OSError as e:
				if self.on_error is not None:
					self.on_error(e)
				return
			is_dir = entry.is_dir(follow_symlinks=self.follow_links)
			if is_dir or entry.is_file() or entry.is_symlink():
				yield from self.filter_files([util.TreeEntry(entry.name, path, lstat, stat)])
			if is_dir:
				yield from self.walk(path, memo)
			return
		if entry.is_dir(follow_symlinks=self.follow_links):
			yield from self.walk(path, memo)
		elif entry.is_file() or (not self.follow_links and entry.is_symlink()):
			yield from self.filter_files([path])

	def _by_pathspec(self, directory: str, memo: dict[str, str]) -> Iterator:
		walk = util._iter_tree_entries_next if self.entries else util._iter_tree_files_next
		return self.filter_files(walk(
			self.root, directory, memo, self.on_error, self.follow_links))

	@staticmethod
	def _ancestors(
		directory: str, start: str, real_start: str, memo: dict[str, str],
	) -> dict[str, str]:
		"""
		What pathspec's *memo* contains while it lists *directory*: every directory
		above it and, in last place, itself.
		"""
		out = {**memo, real_start: start}
		path, real = start, real_start
		below = directory[len(start):].strip(os.sep)
		for name in below.split(os.sep) if below else ():
			path, real = os.path.join(path, name), os.path.join(real, name)
			out[real] = path
		return out
