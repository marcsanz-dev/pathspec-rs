"""
Compare pathspec's backends with pathspec-rs on a git repository of yours.

    pip install pathspec-rs google-re2 hyperscan
    python bench/compare.py path/to/repo
"""

from __future__ import annotations

import subprocess
import sys
import time
from pathlib import Path

import pathspec

import pathspec_rs


def best(fn, repeats=5):
	times = []
	for _ in range(repeats):
		start = time.perf_counter()
		out = fn()
		times.append(time.perf_counter() - start)
	return min(times) * 1000, out


def main() -> int:
	repo = Path(sys.argv[1] if len(sys.argv) > 1 else ".")
	lines = (repo / ".gitignore").read_text(encoding="utf-8", errors="surrogateescape").splitlines()
	raw = subprocess.run(["git", "-C", str(repo), "ls-files", "-z", "--cached", "--others"],
						 capture_output=True, check=True).stdout
	files = [f for f in raw.decode("utf-8", "surrogateescape").split("\0") if f]
	print(f"{len(files):,} files, {len(lines)} .gitignore lines\n")
	print(f"{'':14}{'create':>12}{'match_files':>14}{'check_files':>14}")
	expected = None
	for name in ("simple", "re2", "hyperscan", "pathspec-rs"):
		if name == "pathspec-rs":
			def make():
				return pathspec_rs.GitIgnoreSpec.from_lines(lines)
		else:
			def make(name=name):
				return pathspec.GitIgnoreSpec.from_lines(lines, backend=name)
		try:
			start = time.perf_counter()
			spec = make()
			create = (time.perf_counter() - start) * 1000
		except Exception as e:  # backend not installed
			print(f"{name:14}  not available ({type(e).__name__})")
			continue
		repeats = 1 if name == "simple" else 5
		match, matched = best(lambda: list(spec.match_files(files)), repeats)
		check, _ = best(lambda: list(spec.check_files(files)), repeats)
		if expected is None:
			expected = matched
		print(f"{name:14}{create:9.1f} ms{match:11.1f} ms{check:11.1f} ms"
			  f"{'' if matched == expected else '   DIFFERENT RESULT'}")
	return 0


if __name__ == "__main__":
	sys.exit(main())
