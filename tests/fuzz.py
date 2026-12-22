"""
Differential fuzzing: generates random .gitignore files and paths (with odd
characters on purpose) and compares pathspec-rs with the original pathspec.

Usage:
    python tests/fuzz.py [--specs 3000] [--seed 1]
"""

from __future__ import annotations

import argparse
import random
import sys

import pathspec
import pathspec_rs

ATOMS = [
	"a", "b", "ab", "foo", "bar", "src", "build", "x.txt", "Ñ", "ü", "ẞ", "ß", "K", "k", "ſ", "s",
	"日本", "🙂", " ", "  ", "\t", ".", "..", "-", "_", "$", "^", "(", ")", "+", "{", "}", "|",
	"#", "!", "\\", "\\\\", "\\ ", "\\#", "\\!", "\\*", "\\?", "\\[", "[", "]", "[]]", "[!a]",
	"[^a]", "[a-z]", "[a-]", "[!]]", "[[:alpha:]]", "[\\]]", "[ü-ẞ]", "&&", "--", "~~", "~", "\n",
	"\r", "*", "**", "?", "/", "//", "%", "@", "'", '"', ",", ";", "=", "<", ">", "\x00", "\ue000", "[\ue000-\uffff]", "[!a-\uffff]",
]
SEGMENTS = ["a", "b", "foo", "bar", "build", "src", "x.txt", "A.TXT", "Ñ", "ü", "ẞ", "ß", "ſ", "K",
			"日本", "🙂", " ", "a b", ".hidden", "..", ".", "$x", "(1)", "[x]", "{y}", "a|b", "#c",
			"!d", "e\\f", "-", "~", "tmp", "node_modules", "__pycache__", "x.log", "k", "s",
			"\udcff", "x\udc80.log", "\ud800", "\ue000"]


def random_pattern(rng: random.Random) -> str:
	parts = [rng.choice(ATOMS) for _ in range(rng.randint(1, 5))]
	pat = "".join(parts)
	if rng.random() < 0.15:
		pat = "!" + pat
	if rng.random() < 0.15:
		pat = "/" + pat
	if rng.random() < 0.15:
		pat += "/"
	if rng.random() < 0.05:
		pat += " " * rng.randint(1, 3)
	return pat


def random_path(rng: random.Random) -> str:
	segs = [rng.choice(SEGMENTS) for _ in range(rng.randint(1, 6))]
	p = "/".join(segs)
	r = rng.random()
	if r < 0.1:
		p += "/"
	elif r < 0.15:
		p = "./" + p
	elif r < 0.2:
		p = "/" + p
	elif r < 0.25:
		p = p.replace("/", "\\")
	elif r < 0.27:
		p += "\n"
	return p


def build(kind, lines, impl):
	try:
		if kind != "gitignore":
			cls = pathspec.PathSpec if impl == "orig" else pathspec_rs.PathSpec
			kw = {"backend": "simple"} if impl == "orig" else {}
			return cls.from_lines(kind.removeprefix("ps:"), lines, **kw), None
		cls = pathspec.GitIgnoreSpec if impl == "orig" else pathspec_rs.GitIgnoreSpec
		kw = {"backend": "simple"} if impl == "orig" else {}
		return cls.from_lines(lines, **kw), None
	except Exception as e:  # noqa: BLE001
		return None, f"{type(e).__name__}: {e}"


def main() -> int:
	ap = argparse.ArgumentParser()
	ap.add_argument("--specs", type=int, default=3000)
	ap.add_argument("--paths", type=int, default=150)
	ap.add_argument("--seed", type=int, default=1)
	args = ap.parse_args()
	rng = random.Random(args.seed)
	mismatches = 0
	rust = fallback = errors_same = 0
	for i in range(args.specs):
		lines = [random_pattern(rng) for _ in range(rng.randint(1, 25))]
		paths = [random_path(rng) for _ in range(args.paths)]
		for kind in ("gitwildmatch", "ps:gitignore", "gitignore"):
			o, eo = build(kind, lines, "orig")
			m, em = build(kind, lines, "rust")
			if eo or em:
				if eo != em:
					mismatches += 1
					print(f"[{i}] different exception {kind}: orig={eo} rust={em} lines={lines!r}")
				else:
					errors_same += 1
				continue
			if isinstance(m._backend, pathspec_rs.RustBackend):
				rust += 1
			else:
				fallback += 1
			a = [(r.include, r.index) for r in o.check_files(paths)]
			b = [(r.include, r.index) for r in m.check_files(paths)]
			if a != b:
				mismatches += 1
				for p, x, y in zip(paths, a, b):
					if x != y:
						print(f"[{i}] {kind} path={p!r} orig={x} rust={y}\n     lines={lines!r}")
						break
	print(f"specs={args.specs} x3 | Rust={rust} | fallback={fallback} | "
		  f"same errors={errors_same} | DIFFERENCES={mismatches}")
	return 1 if mismatches else 0


if __name__ == "__main__":
	sys.exit(main())
