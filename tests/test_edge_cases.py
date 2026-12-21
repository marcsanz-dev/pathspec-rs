"""Casos límite escritos a mano: pathspec-rs debe responder igual que pathspec."""

from __future__ import annotations

import json
from pathlib import Path

import pathspec

import pathspec_rs

CASES = [
	json.loads(line)
	for line in (Path(__file__).parent / "data" / "edge_cases.jsonl").read_text(encoding="utf-8").split("\n")
	if line
]
# Con estos patrones pathspec tarda un tiempo exponencial en responder.
HANGS = {"adv-long-659", "adv-long-660", "adv-long-661"}


def outcome(make, path):
	try:
		return [(r.include, r.index) for r in make().check_files([path])]
	except Exception as e:  # noqa: BLE001
		return type(e).__name__, str(e)


def test_edge_cases_match_pathspec():
	assert len(CASES) > 900
	for case in CASES:
		if case["id"] in HANGS:
			continue
		path = case["path"] + ("/" if case["is_dir"] and not case["path"].endswith("/") else "")
		lines = case["patterns"]
		for orig, mine in (
			(lambda: pathspec.GitIgnoreSpec.from_lines(lines, backend="simple"),
			 lambda: pathspec_rs.GitIgnoreSpec.from_lines(lines)),
			(lambda: pathspec.PathSpec.from_lines("gitignore", lines, backend="simple"),
			 lambda: pathspec_rs.PathSpec.from_lines("gitignore", lines)),
		):
			assert outcome(orig, path) == outcome(mine, path), case["id"]


def test_cases_that_hang_pathspec_finish():
	for case in CASES:
		if case["id"] in HANGS:
			list(pathspec_rs.GitIgnoreSpec.from_lines(case["patterns"]).check_files([case["path"]]))
