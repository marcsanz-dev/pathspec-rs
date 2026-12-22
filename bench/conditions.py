"""
Time a directory walk under conditions that have to be prepared from outside: an empty
disk cache, a network drive... Every measurement is made by a new process, and `--before`
is a command that runs before each one (for example, to empty the cache).

    python bench/conditions.py TREE --label "cold disk" --before "..." [--rounds 7]

The libraries take turns, so that a change in the machine affects them all. If
GITHUB_STEP_SUMMARY is defined, the table is added to that file.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import statistics
import subprocess
import sys
import time
from pathlib import Path

LIBRARIES = {
	"pathspec, as installed": "simple",
	"pathspec + re2": "re2",
	"pathspec + hyperscan": "hyperscan",
	"pathspec-rs": "rust",
}
THREADS = (1, 2, 4, 8, 16, 32)


def child(backend: str, tree: str) -> None:
	if backend.startswith("rust"):
		import pathspec_rs as library
		library.set_walk_threads(int(backend[4:] or 0))
		kw = {}
	else:
		import pathspec as library
		kw = {"backend": backend}
	# What is only done once, such as importing the engine, is left out.
	list(library.GitIgnoreSpec.from_lines(["x"], **kw).match_files(["x"]))
	start = time.perf_counter()
	lines = Path(tree, ".gitignore").read_text(encoding="utf-8").splitlines()
	spec = library.GitIgnoreSpec.from_lines(lines, **kw)
	files = list(spec.match_tree_files(tree, negate=True))
	seconds = time.perf_counter() - start
	digest = hashlib.sha256("\n".join(sorted(files)).encode("utf-8", "surrogatepass")).hexdigest()
	print(json.dumps({"ms": seconds * 1000, "files": len(files), "digest": digest}))


def main() -> int:
	ap = argparse.ArgumentParser()
	ap.add_argument("tree")
	ap.add_argument("--label", default="warm")
	ap.add_argument("--before", default="")
	ap.add_argument("--rounds", type=int, default=7)
	ap.add_argument("--threads", action="store_true", help="also try pathspec-rs with several numbers of threads")
	args = ap.parse_args()
	if args.threads:
		LIBRARIES.update({f"pathspec-rs, {n} threads": f"rust{n}" for n in THREADS})
	sys.stdout.reconfigure(encoding="utf-8")

	def run(backend: str) -> dict:
		if args.before:
			subprocess.run(args.before, shell=True, check=True, stdout=subprocess.DEVNULL)
		out = subprocess.run([sys.executable, __file__, "child", backend, args.tree],
							 check=True, stdout=subprocess.PIPE, text=True)
		return json.loads(out.stdout)

	available = {}
	for name, backend in LIBRARIES.items():
		try:
			run(backend)  # also loads the libraries themselves, which are not measured
			available[name] = backend
		except subprocess.CalledProcessError:
			print(f"not available here: {name}")
	times: dict[str, list[float]] = {name: [] for name in available}
	seen = set()
	for _ in range(args.rounds):
		for name, backend in available.items():
			result = run(backend)
			times[name].append(result["ms"])
			seen.add((result["files"], result["digest"]))
	assert len(seen) == 1, f"different results: {seen}"

	ours = statistics.median(times["pathspec-rs"])
	rows = [f"### {args.label}: {next(iter(seen))[0]} files, {os.cpu_count()} processors", "",
			"| | median ms | min–max | pathspec-rs is faster by |", "|---|---|---|---|"]
	for name, values in times.items():
		median = statistics.median(values)
		rows.append(f"| {name} | {median:.0f} | {min(values):.0f}–{max(values):.0f} | {median / ours:.1f}x |")
	text = "\n".join(rows) + "\n"
	print(text)
	if summary := os.environ.get("GITHUB_STEP_SUMMARY"):
		with open(summary, "a", encoding="utf-8") as f:
			f.write(text + "\n")
	return 0


if __name__ == "__main__":
	if len(sys.argv) > 1 and sys.argv[1] == "child":
		child(sys.argv[2], sys.argv[3])
	else:
		sys.exit(main())
