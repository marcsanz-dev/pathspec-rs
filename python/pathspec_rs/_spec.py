"""
Subclases de `pathspec.PathSpec` y `pathspec.GitIgnoreSpec` que usan el núcleo
Rust y procesan las listas de rutas por lotes.

Por qué por lotes: el bucle de Python de `match_files()` (normalizar cada ruta
y llamar al backend archivo a archivo) cuesta por sí solo más que todo el
trabajo de Rust. Aquí se manda a Rust un bloque de rutas en una sola llamada y
Rust también normaliza. Los bloques empiezan pequeños y van creciendo, para no
adelantar trabajo si quien consume solo quiere los primeros resultados.
"""

from __future__ import annotations

from collections.abc import Collection, Iterable, Iterator
from itertools import compress
from typing import Optional

import pathspec
from pathspec.patterns.gitignore.basic import GitIgnoreBasicPattern
from pathspec.patterns.gitignore.spec import GitIgnoreSpecPattern
from pathspec.util import (
	NORMALIZE_PATH_SEPS, CheckResult, _is_iterable, lookup_pattern, normalize_file)

from ._backend import RustBackend
from ._pathspec_rs import CODE_FALLBACK
from ._patterns import LazyBasicPattern, LazySpecPattern, Unsupported

# Referencias a los métodos originales tomadas al importar, por si alguien
# sustituye `pathspec.PathSpec` por nuestra clase (como hacen los tests).
_ORIG_PS_MAKE = pathspec.PathSpec._make_backend
_ORIG_GI_MAKE = pathspec.GitIgnoreSpec._make_backend

_FIRST_CHUNK = 256
_MAX_CHUNK = 65_536
_INCLUDE = (None, True, False)  # código -> valor de include
_FALLBACK_BYTE = bytes([CODE_FALLBACK])
# Tablas para bytes.translate(): código -> 1 si la ruta se devuelve.
_MASK = bytes([0, 1, 0, 0] + [0] * 252)
_MASK_NEGATE = bytes([1, 0, 1, 0] + [0] * 252)


def _chunks(items: Iterable) -> Iterator[tuple[list, Optional[BaseException]]]:
	"""
	Parte *items* en bloques crecientes. Si el iterable lanza una excepción a
	mitad, devuelve primero lo leído hasta entonces junto con la excepción, para
	que se procese en el mismo orden que lo haría pathspec.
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
		except BaseException as e:  # noqa: BLE001 - se relanza tal cual
			error = e
		yield chunk, error
		if error is not None:
			return
		size = min(size * 2, max_size)


def _seps(separators: Optional[Collection[str]]) -> Optional[list[str]]:
	"""Separadores para Rust, o None si hay que usar el camino de Python."""
	if separators is None:
		return list(NORMALIZE_PATH_SEPS)
	seps = list(separators)
	if all(type(s) is str for s in seps):
		return seps
	return None


def _lazy_ok(backend, test_factory) -> bool:
	"""¿Va a usarse Rust? Entonces los patrones pueden retrasar `re.compile`."""
	return backend in (None, "best", "rust") and test_factory is None


def _make(name, patterns, *, gitignore: bool, original):
	if name in (None, "best", "rust"):
		try:
			return RustBackend(patterns, gitignore=gitignore)
		except Unsupported:
			name = "best"
	return original(name, patterns)


class _RustMixin:
	"""Sustituye los métodos que recorren muchas rutas por versiones por lotes."""

	_backend: object

	def _rust(self) -> Optional[RustBackend]:
		backend = self._backend
		return backend if isinstance(backend, RustBackend) else None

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
				# Camino rápido: el filtrado lo hace itertools.compress en C.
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


class PathSpec(_RustMixin, pathspec.PathSpec):
	"""`pathspec.PathSpec` con backend Rust por defecto."""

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
	"""`pathspec.GitIgnoreSpec` con backend Rust por defecto."""

	@classmethod
	def from_lines(cls, lines, pattern_factory=None, *, backend=None, _test_backend_factory=None):
		if (isinstance(lines, (str, bytes)) or callable(lines)) and _is_iterable(pattern_factory):
			# pathspec admite los argumentos en el orden de PathSpec.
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
