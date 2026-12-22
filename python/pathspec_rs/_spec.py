"""
Subclasses of `pathspec.PathSpec` and `pathspec.GitIgnoreSpec` that use the Rust
core and process lists of paths in batches.

Why batches: the Python loop in `match_files()` (normalize each path and call the
backend, one file at a time) costs more than all the work done by Rust. Here a
block of paths is sent to Rust in a single call, and Rust normalizes them too.
Blocks start small and grow, so as not to do work in advance if the consumer only
wants the first results.
"""

from __future__ import annotations

import os
from collections.abc import Collection, Iterable, Iterator
from itertools import compress
from typing import Optional

import pathspec
from pathspec.patterns.gitignore.basic import GitIgnoreBasicPattern
from pathspec.patterns.gitignore.spec import GitIgnoreSpecPattern
from pathspec.util import (
	NORMALIZE_PATH_SEPS, CheckResult, TreeEntry, _is_iterable, lookup_pattern, normalize_file)

from ._backend import RustBackend
from ._pathspec_rs import CODE_FALLBACK
from ._patterns import LazyBasicPattern, LazySpecPattern, Unsupported

# The original methods, taken on import in case somebody replaces
# `pathspec.PathSpec` with our class (as the tests do).
_ORIG_PS_MAKE = pathspec.PathSpec._make_backend
_ORIG_GI_MAKE = pathspec.GitIgnoreSpec._make_backend

_FIRST_CHUNK = 256
_MAX_CHUNK = 65_536
_INCLUDE = (None, True, False)  # code -> value of include
_FALLBACK_BYTE = bytes([CODE_FALLBACK])
# Tables for bytes.translate(): code -> 1 if the path is returned.
_MASK = bytes([0, 1, 0, 0] + [0] * 252)
_MASK_NEGATE = bytes([1, 0, 1, 0] + [0] * 252)


def _chunks(items: Iterable) -> Iterator[tuple[list, Optional[BaseException]]]:
	"""
	Split *items* into growing blocks. If the iterable raises an exception half way,
	yield what had been read up to then together with the exception, so that it is
	processed in the same order as pathspec would.
	"""
	it = iter(items)
	size = _FIRST_CHUNK
	max_size = _MAX_CHUNK
	while True:
		chunk: list = []
		error: Optional[BaseException] = None
		try:
			for _ in range(size):
				chunk.append(next(it))
		except StopIteration:
			if chunk:
				yield chunk, None
			return
		except BaseException as e:  # noqa: BLE001 - raised again as it is
			error = e
		yield chunk, error
		if error is not None:
			return
		size = min(size * 2, max_size)


def _seps(separators: Optional[Collection[str]]) -> Optional[list[str]]:
	"""The separators for Rust, or None if the Python path has to be used."""
	if separators is None:
		return list(NORMALIZE_PATH_SEPS)
	seps = list(separators)
	if all(type(s) is str for s in seps):
		return seps
	return None


def _lazy_ok(backend, test_factory) -> bool:
	"""Is Rust going to be used? Then patterns can postpone `re.compile`."""
	return backend in (None, "best", "rust") and test_factory is None


def _make(name, patterns, *, gitignore: bool, original):
	if name in (None, "best", "rust"):
		try:
			return RustBackend(patterns, gitignore=gitignore)
		except Unsupported:
			name = "best"
	return original(name, patterns)


class _RustMixin:
	"""Replaces the methods that go through many paths with batched versions."""

	_backend: object

	def _rust(self) -> Optional[RustBackend]:
		backend = self._backend
		return backend if isinstance(backend, RustBackend) else None

	def match_file(self, file, separators: Optional[Collection[str]] = None) -> bool:
		if separators is None and type(self._backend) is RustBackend:
			# In a single call: here every step in Python counts.
			result = self._backend._matcher.match_path(file)
			if result is not None:
				return result
		return super().match_file(file, separators)  # type: ignore[misc]

	def check_file(self, file, separators: Optional[Collection[str]] = None) -> CheckResult:
		if separators is None and type(self._backend) is RustBackend:
			result = self._backend._matcher.check_path(file, CheckResult)
			if result is not None:
				return result
		return super().check_file(file, separators)  # type: ignore[misc]

	def match_files(
		self,
		files: Iterable,
		separators: Optional[Collection[str]] = None,
		*,
		negate: Optional[bool] = None,
	) -> Iterator:
		backend = self._rust()
		seps = _seps(separators) if backend is not None else None
		if backend is None or seps is None or not _is_iterable(files):
			yield from super().match_files(files, separators, negate=negate)  # type: ignore[misc]
			return
		table = _MASK_NEGATE if negate else _MASK
		for chunk, error in _chunks(files):
			codes, _ = backend.match_batch(chunk, seps)
			if _FALLBACK_BYTE not in codes:
				# Fast path: itertools.compress does the filtering in C.
				yield from compress(chunk, codes.translate(table))
				if error is not None:
					raise error
				continue
			for orig_file, code in zip(chunk, codes):
				if code == CODE_FALLBACK:
					include, _index = backend.match_file(normalize_file(orig_file, separators))
				else:
					include = _INCLUDE[code]
				if negate:
					include = not include
				if include:
					yield orig_file
			if error is not None:
				raise error

	def check_files(
		self,
		files: Iterable,
		separators: Optional[Collection[str]] = None,
	) -> Iterator[CheckResult]:
		backend = self._rust()
		seps = _seps(separators) if backend is not None else None
		if backend is None or seps is None or not _is_iterable(files):
			yield from super().check_files(files, separators)  # type: ignore[misc]
			return
		for chunk, error in _chunks(files):
			results, pending = backend.check_batch(chunk, seps)
			if not pending:
				yield from results
			else:
				todo = set(pending)
				for i, result in enumerate(results):
					if i in todo:
						include, index = backend.match_file(normalize_file(chunk[i], separators))
						result = CheckResult(chunk[i], include, index)
					yield result
			if error is not None:
				raise error

	def match_entries(
		self,
		entries: Iterable,
		separators: Optional[Collection[str]] = None,
		*,
		negate: Optional[bool] = None,
	) -> Iterator:
		backend = self._rust()
		seps = _seps(separators) if backend is not None else None
		if backend is None or seps is None or not _is_iterable(entries):
			yield from super().match_entries(entries, separators, negate=negate)  # type: ignore[misc]
			return
		for chunk, error in _chunks(entries):
			paths = [entry.path for entry in chunk]
			codes, _ = backend.match_batch(paths, seps)
			if _FALLBACK_BYTE not in codes:
				yield from compress(chunk, codes.translate(_MASK_NEGATE if negate else _MASK))
				if error is not None:
					raise error
				continue
			for entry, path, code in zip(chunk, paths, codes):
				if code == CODE_FALLBACK:
					include, _index = backend.match_file(normalize_file(path, separators))
				else:
					include = _INCLUDE[code]
				if negate:
					include = not include
				if include:
					yield entry
			if error is not None:
				raise error

	def _walk_tree(self, mode, root, on_error, follow_links, filter_files):
		"""
		The results for a tree walked by Rust, or None if pathspec has to do it. *mode*
		is one of the constants of `_walk.py`, which is not imported until it is needed.
		"""
		backend = self._rust()
		if backend is None:
			return None
		if on_error is not None and not callable(on_error):
			raise TypeError(f"on_error:{on_error!r} is not callable.")
		from ._walk import CHECK, TreeWalk, is_utf8, stats_are_exact
		if mode > CHECK and not stats_are_exact():
			return None
		root = os.path.abspath(root)
		if not is_utf8(root):
			return None
		follow = True if follow_links is None else follow_links
		return TreeWalk(backend._matcher, mode, root, on_error, follow, filter_files).walk()

	def match_tree_files(self, root, on_error=None, follow_links=None, *, negate=None) -> Iterator[str]:
		results = None
		if type(self).match_files is _RustMixin.match_files:
			results = self._walk_tree(
				1 if negate else 0, root, on_error, follow_links,
				lambda files: self.match_files(files, negate=negate))
		if results is None:
			results = super().match_tree_files(root, on_error, follow_links, negate=negate)  # type: ignore[misc]
		yield from results

	def match_tree_entries(self, root, on_error=None, follow_links=None, *, negate=None) -> Iterator[TreeEntry]:
		results = None
		if type(self).match_entries is _RustMixin.match_entries:
			results = self._walk_tree(
				4 if negate else 3, root, on_error, follow_links,
				lambda entries: self.match_entries(entries, negate=negate))
		if results is None:
			results = super().match_tree_entries(root, on_error, follow_links, negate=negate)  # type: ignore[misc]
		yield from results

	def check_tree_files(self, root, on_error=None, follow_links=None) -> Iterator[CheckResult]:
		results = None
		if type(self).check_files is _RustMixin.check_files:
			results = self._walk_tree(2, root, on_error, follow_links, self.check_files)
		if results is None:
			results = super().check_tree_files(root, on_error, follow_links)  # type: ignore[misc]
		yield from results


class PathSpec(_RustMixin, pathspec.PathSpec):
	"""`pathspec.PathSpec` with the Rust backend by default."""

	@classmethod
	def from_lines(cls, pattern_factory, lines, *, backend=None, _test_backend_factory=None):
		if _lazy_ok(backend, _test_backend_factory) and (
			pattern_factory is GitIgnoreBasicPattern
			or (pattern_factory == "gitignore" and lookup_pattern("gitignore") is GitIgnoreBasicPattern)
		):
			pattern_factory = LazyBasicPattern
		return super().from_lines(
			pattern_factory, lines, backend=backend, _test_backend_factory=_test_backend_factory)

	@staticmethod
	def _make_backend(name, patterns):
		return _make(name, patterns, gitignore=False, original=_ORIG_PS_MAKE)


class GitIgnoreSpec(_RustMixin, pathspec.GitIgnoreSpec):
	"""`pathspec.GitIgnoreSpec` with the Rust backend by default."""

	@classmethod
	def from_lines(cls, lines, pattern_factory=None, *, backend=None, _test_backend_factory=None):
		if (isinstance(lines, (str, bytes)) or callable(lines)) and _is_iterable(pattern_factory):
			# pathspec accepts the arguments in the order of PathSpec too.
			pattern_factory, lines = lines, pattern_factory
		if _lazy_ok(backend, _test_backend_factory) and (
			pattern_factory is None
			or pattern_factory is GitIgnoreSpecPattern
			or pattern_factory == "gitignore"
		):
			pattern_factory = LazySpecPattern
		return super().from_lines(
			lines, pattern_factory, backend=backend, _test_backend_factory=_test_backend_factory)

	@staticmethod
	def _make_backend(name, patterns):
		return _make(name, patterns, gitignore=True, original=_ORIG_GI_MAKE)
