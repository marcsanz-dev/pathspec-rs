"""
A process that has used threads and then forks (`multiprocessing` on Linux) leaves the
child without them: waiting for one there would block it forever.
"""

from __future__ import annotations

import os
import signal
import time

import pytest

import pathspec_rs

pytestmark = [
	pytest.mark.skipif(not hasattr(os, "fork"), reason="no fork()"),
	pytest.mark.filterwarnings("ignore::DeprecationWarning"),
]


def in_child(function, seconds: float = 20) -> None:
	"""Run *function* in a forked child. Fails if it blocks or returns false."""
	pid = os.fork()
	if pid == 0:
		code = 1
		try:
			code = 0 if function() else 1
		finally:
			os._exit(code)
	end = time.monotonic() + seconds
	while time.monotonic() < end:
		done, status = os.waitpid(pid, os.WNOHANG)
		if done:
			assert status == 0
			return
		time.sleep(0.02)
	os.kill(pid, signal.SIGKILL)
	os.waitpid(pid, 0)
	pytest.fail("the child process is blocked")


@pytest.fixture
def tree(tmp_path):
	for i in range(200):
		(tmp_path / f"d{i}" / "sub").mkdir(parents=True)
		(tmp_path / f"d{i}" / "sub" / "x.log").write_bytes(b"")
	return tmp_path


def test_long_lists_after_fork():
	spec = pathspec_rs.GitIgnoreSpec.from_lines(["*.log"])
	paths = [f"d/{i}.log" for i in range(100_000)]

	def run() -> bool:
		return len(list(spec.match_files(paths))) == len(paths)
	assert run()
	in_child(run)
	assert run()


def test_tree_after_fork(tree):
	spec = pathspec_rs.GitIgnoreSpec.from_lines(["*.log"])

	def run() -> bool:
		return len(list(spec.match_tree_files(tree))) == 200
	assert run()
	in_child(run)
	assert run()


def test_walk_that_started_before_the_fork(tree):
	spec = pathspec_rs.GitIgnoreSpec.from_lines(["*.log"])
	iterator = spec.match_tree_files(tree)
	first = [next(iterator) for _ in range(5)]
	in_child(lambda: len(first + list(iterator)) == 200)
	assert len(first + list(iterator)) == 200
