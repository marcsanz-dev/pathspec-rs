"""
Benchmark of `match_tree_files()`: walking a directory tree and filtering it.

    python bench/tree.py DIR [DIR ...] [--rounds 5] [--json out.json]

Each DIR must have a .gitignore. The variants are interleaved, so that a busy moment
of the machine does not favour any of them, and all of them must return the same
list. The median and the range are shown; --json saves every sample. Everything is
measured with a warm file system cache. re2 and hyperscan are optional.
"""

from __future__ import annotations

import argparse
import json
import os
import platform
import statistics
import time
from pathlib import Path

import pathspec
from pathspec import util

import pathspec_rs

THREADS = (1, 2, 4, 8)


def variants(lines: list[str], root: str) -> dict:
	"""name -> (function that returns the list of files, slow?)"""
	out = {}
	for backend in ("simple", "re2", "hyperscan"):
		try:
			spec = pathspec.GitIgnoreSpec.from_lines(lines, backend=backend)
		except Exception as e:  # noqa: BLE001
			print(f"  ({backend} is not available: {e})")
			continue
		out[f"pathspec {backend}"] = (lambda s=spec: list(s.match_tree_files(root, negate=True)), True)
	ours = pathspec_rs.GitIgnoreSpec.from_lines(lines)
	out["pathspec's walk + Rust filter"] = (
		lambda: list(ours.match_files(util.iter_tree_files(root), negate=True)), True)
	for n in THREADS:
		def run(n=n):
			pathspec_rs.set_walk_threads(n)
			return list(ours.match_tree_files(root, negate=True))
		out[f"pathspec-rs, {n} thread{'s' * (n > 1)}"] = (run, False)

	def first():
		pathspec_rs.set_walk_threads(0)
		next(ours.match_tree_files(root, negate=True), None)
	out["pathspec-rs, first result only"] = (first, False)
	# For reference: what it costs just to list the tree.
	out["(only pathspec's walk)"] = (lambda: [None for _ in util.iter_tree_files(root)] and None, True)
	out["(only os.walk)"] = (lambda: [f for _, _, files in os.walk(root) for f in files] and None, True)
	return out


def main() -> None:
	ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
	ap.add_argument("dirs", nargs="+", type=Path)
	ap.add_argument("--rounds", type=int, default=5)
	ap.add_argument("--json", type=Path)
	args = ap.parse_args()
	report: dict = {"python": platform.python_version(), "system": platform.platform(), "trees": {}}
	print(f"{report['system']} | Python {report['python']} | pathspec {pathspec.__version__}")
	for root in args.dirs:
		lines = (root / ".gitignore").read_text(encoding="utf-8").splitlines()
		runs = variants(lines, str(root))
		n_files = len(list(util.iter_tree_files(str(root))))  # also warms up the cache
		samples: dict = {name: [] for name in runs}
		expected = None
		for i in range(args.rounds):
			order = list(runs) if i % 2 == 0 else list(reversed(runs))
			for name in order:
				run, slow = runs[name]
				for _ in range(1 if slow else 3):
					t = time.perf_counter()
					result = run()
					samples[name].append((time.perf_counter() - t) * 1e3)
					if result is not None:
						expected = expected or result
						assert result == expected, name
		n_dirs = sum(1 for _ in os.walk(root))
		report["trees"][root.name] = {
			"files": n_files, "dirs": n_dirs, "patterns": len(lines), "returned": len(expected or ()), "ms": samples}
		print(f"\n{root.name}: {n_files:,} files, {n_dirs:,} folders, {len(lines)} lines in .gitignore")
		base = statistics.median(samples["pathspec simple"])
		for name, ms in samples.items():
			med = statistics.median(ms)
			ratio = "" if "only" in name else f"{base / med:6.1f}x"
			print(f"  {name:32}{med:9.1f} ms   ({min(ms):.1f} - {max(ms):.1f}, n={len(ms)}) {ratio}", flush=True)
	if args.json:
		args.json.write_text(json.dumps(report, indent=1), encoding="utf-8")


if __name__ == "__main__":
	main()
