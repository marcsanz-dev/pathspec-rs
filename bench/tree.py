"""
Benchmark of `match_tree_files()`: walking a directory tree and filtering it.

    python bench/tree.py DIR [DIR ...] [--entries] [--rounds 5] [--json out.json]

With --entries it measures `match_tree_entries()`, which also returns the directories
and the metadata of everything.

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

THREADS = (1, 2, 4, 8, 16)


def variants(lines: list[str], root: str, entries: bool) -> dict:
	"""name -> (function that returns the list of files, slow?)"""
	def run_spec(spec) -> list[str]:
		if entries:
			return [e.path for e in spec.match_tree_entries(root, negate=True)]
		return list(spec.match_tree_files(root, negate=True))
	walk = util.iter_tree_entries if entries else util.iter_tree_files
	out = {}
	for backend in ("simple", "re2", "hyperscan"):
		try:
			spec = pathspec.GitIgnoreSpec.from_lines(lines, backend=backend)
		except Exception as e:  # noqa: BLE001
			print(f"  ({backend} is not available: {e})")
			continue
		out[f"pathspec {backend}"] = (lambda s=spec: run_spec(s), True)
	ours = pathspec_rs.GitIgnoreSpec.from_lines(lines)
	if not entries:
		out["pathspec's walk + Rust filter"] = (
			lambda: list(ours.match_files(walk(root), negate=True)), True)
	for n in THREADS:
		def run(n=n):
			pathspec_rs.set_walk_threads(n)
			return run_spec(ours)
		out[f"pathspec-rs, {n} thread{'s' * (n > 1)}"] = (run, False)

	def first():
		pathspec_rs.set_walk_threads(0)
		method = ours.match_tree_entries if entries else ours.match_tree_files
		next(method(root, negate=True), None)
	out["pathspec-rs, first result only"] = (first, False)
	# For reference: what it costs just to list the tree.
	out["(only pathspec's walk)"] = (lambda: [None for _ in walk(root)] and None, True)
	out["(only os.walk)"] = (lambda: [f for _, _, files in os.walk(root) for f in files] and None, True)
	return out


def main() -> None:
	ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
	ap.add_argument("dirs", nargs="+", type=Path)
	ap.add_argument("--rounds", type=int, default=5)
	ap.add_argument("--entries", action="store_true", help="measure match_tree_entries()")
	ap.add_argument("--json", type=Path)
	args = ap.parse_args()
	report: dict = {"python": platform.python_version(), "system": platform.platform(), "trees": {}}
	print(f"{report['system']} | Python {report['python']} | pathspec {pathspec.__version__}")
	for root in args.dirs:
		lines = (root / ".gitignore").read_text(encoding="utf-8").splitlines()
		runs = variants(lines, str(root), args.entries)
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
