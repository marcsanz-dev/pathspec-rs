"""
Ejecuta la suite de tests OFICIAL de pathspec (clonada en third_party/) contra
pathspec-rs, sin modificar sus archivos.

Qué hace:
- Sustituye `PathSpec` y `GitIgnoreSpec` dentro de los módulos de test por las
  clases de pathspec-rs (así los tests que no eligen backend usan Rust).
- Cambia la lista BACKENDS de los tests a ["rust"], así que cada caso
  parametrizado se ejecuta con: simple (sin optimizar), simple, y rust.
- Opciones para forzar los caminos difíciles del código:
    --parallel-min N   umbral para usar varios hilos (0 = siempre en paralelo)
    --chunk N          tamaño de bloque fijo (1 = una ruta por bloque)

Uso:
    .venv/Scripts/python pathspec-rs/tests/run_upstream_suite.py [--parallel-min 0] [--chunk 1]
"""

from __future__ import annotations

import argparse
import sys
import unittest
from pathlib import Path

import pathspec_rs  # Importar antes de tocar sys.path: usa el pathspec instalado.
from pathspec_rs import _spec

ROOT = Path(__file__).resolve().parents[1]
UPSTREAM = next(
	(d / "third_party" / "python-pathspec" for d in (ROOT, ROOT.parent) if (d / "third_party").exists()),
	ROOT / "third_party" / "python-pathspec",
)
MODULES = [
	"tests.test_01_util",
	"tests.test_02_gitignore_base",
	"tests.test_03_gitignore_basic",
	"tests.test_04_gitignore_spec",
	"tests.test_05_pathspec",
	"tests.test_06_gitignore",
]


def main() -> int:
	parser = argparse.ArgumentParser()
	parser.add_argument("--parallel-min", type=int, default=None)
	parser.add_argument("--chunk", type=int, default=None)
	parser.add_argument("-v", "--verbose", action="store_true")
	args = parser.parse_args()

	if args.parallel_min is not None:
		pathspec_rs.set_parallel_min(args.parallel_min)
	if args.chunk is not None:
		_spec._FIRST_CHUNK = args.chunk
		_spec._MAX_CHUNK = args.chunk

	# Contadores: cuántos specs usaron Rust y cuántos cayeron al backend original.
	stats = {"rust": 0, "fallback": 0, "batch_calls": 0, "single_calls": 0}
	orig_make = _spec._make

	def counting_make(name, patterns, *, gitignore, original):
		backend = orig_make(name, patterns, gitignore=gitignore, original=original)
		if name in (None, "best", "rust"):
			stats["rust" if isinstance(backend, pathspec_rs.RustBackend) else "fallback"] += 1
		return backend

	_spec._make = counting_make
	orig_batch = pathspec_rs.RustBackend.match_batch
	orig_single = pathspec_rs.RustBackend.match_file

	def counting_batch(self, *a, **k):
		stats["batch_calls"] += 1
		return orig_batch(self, *a, **k)

	def counting_single(self, *a, **k):
		stats["single_calls"] += 1
		return orig_single(self, *a, **k)

	orig_check = pathspec_rs.RustBackend.check_batch

	def counting_check(self, *a, **k):
		stats["batch_calls"] += 1
		return orig_check(self, *a, **k)

	pathspec_rs.RustBackend.match_batch = counting_batch
	pathspec_rs.RustBackend.check_batch = counting_check
	pathspec_rs.RustBackend.match_file = counting_single

	sys.path.insert(0, str(UPSTREAM))
	import importlib

	suite = unittest.TestSuite()
	loader = unittest.TestLoader()
	for name in MODULES:
		mod = importlib.import_module(name)
		if hasattr(mod, "PathSpec"):
			mod.PathSpec = pathspec_rs.PathSpec
		if hasattr(mod, "GitIgnoreSpec"):
			mod.GitIgnoreSpec = pathspec_rs.GitIgnoreSpec
		if hasattr(mod, "BACKENDS"):
			mod.BACKENDS[:] = ["rust"]
		suite.addTests(loader.loadTestsFromModule(mod))

	import pathspec
	print(f"pathspec {pathspec.__version__} desde {Path(pathspec.__file__).parent}")
	print(f"pathspec-rs {pathspec_rs.__version__} | parallel_min={pathspec_rs.get_parallel_min()} "
		  f"| chunk={_spec._FIRST_CHUNK}..{_spec._MAX_CHUNK}")
	result = unittest.TextTestRunner(verbosity=2 if args.verbose else 1).run(suite)
	print(f"Specs con backend Rust: {stats['rust']} | caídos al original: {stats['fallback']} "
		  f"| llamadas por lotes: {stats['batch_calls']} | llamadas sueltas: {stats['single_calls']}")
	return 0 if result.wasSuccessful() else 1


if __name__ == "__main__":
	sys.exit(main())
