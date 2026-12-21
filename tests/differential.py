"""
Pruebas diferenciales: pathspec-rs contra pathspec original (backend "simple")
con los datos reales de testdata/ (reunidos por agentes independientes).

La referencia es pathspec: pathspec-rs tiene que devolver EXACTAMENTE lo mismo
(include e índice del patrón) para cada ruta, o lanzar la misma excepción.
Aparte, como información, se cuenta en qué casos pathspec no coincide con git
(eso serían fallos de pathspec, no nuestros).

Uso:
    .venv/Scripts/python pathspec-rs/tests/differential.py [--quick]
"""

from __future__ import annotations

import argparse
import json
import random
import sys
import time
import traceback
from pathlib import Path

import pathspec
import pathspec_rs

ROOT = Path(__file__).resolve().parents[1]
TESTDATA = next((d / "testdata" for d in (ROOT, ROOT.parent) if (d / "testdata").exists()), ROOT / "testdata")
REPORT = ROOT / "tests" / "differential_report.json"


# ---------------------------------------------------------------------------
# Utilidades
# ---------------------------------------------------------------------------

def read_lines(path: Path) -> list[str]:
	"""Lee un .gitignore como lo haría un usuario: texto con sus líneas tal cual."""
	data = path.read_bytes()
	text = data.decode("utf-8", errors="surrogateescape")
	return text.splitlines()


def read_paths(path: Path) -> list[str]:
	if not path.exists():
		return []
	text = path.read_bytes().decode("utf-8", errors="surrogateescape")
	return [p for p in text.split("\n") if p]


def build(kind: str, lines: list[str], impl: str):
	"""Crea el spec original (simple) o el de pathspec-rs. Devuelve (spec, error)."""
	try:
		if kind != "gitignore":
			factory = "gitignore" if kind == "basic" else "gitwildmatch"
			if impl == "orig":
				return pathspec.PathSpec.from_lines(factory, lines, backend="simple"), None
			return pathspec_rs.PathSpec.from_lines(factory, lines), None
		if impl == "orig":
			return pathspec.GitIgnoreSpec.from_lines(lines, backend="simple"), None
		return pathspec_rs.GitIgnoreSpec.from_lines(lines), None
	except Exception as e:  # noqa: BLE001
		return None, f"{type(e).__name__}: {e}"


class Tally:
	def __init__(self) -> None:
		self.checked = 0
		self.mismatches: list[dict] = []
		self.errors: list[dict] = []
		self.fallback_specs = 0
		self.rust_specs = 0

	def add_mismatch(self, **kw) -> None:
		if len(self.mismatches) < 200:
			self.mismatches.append(kw)
		else:
			self.mismatches[-1]["more"] = self.mismatches[-1].get("more", 0) + 1


def compare(tally: Tally, label: str, kind: str, lines: list[str], paths: list[str]) -> None:
	"""Compara check_files, match_files y check_file de ambas implementaciones."""
	orig, err_o = build(kind, lines, "orig")
	mine, err_m = build(kind, lines, "rust")
	if err_o or err_m:
		if (err_o or "").split(":")[0] != (err_m or "").split(":")[0]:
			tally.add_mismatch(where=label, kind=kind, problem="excepción distinta al compilar",
							   orig=err_o, rust=err_m)
		return
	if isinstance(mine._backend, pathspec_rs.RustBackend):
		tally.rust_specs += 1
	else:
		tally.fallback_specs += 1

	a = [(r.include, r.index) for r in orig.check_files(paths)]
	b = [(r.include, r.index) for r in mine.check_files(paths)]
	tally.checked += len(paths)
	if a != b:
		bad = [(p, x, y) for p, x, y in zip(paths, a, b) if x != y]
		for p, x, y in bad[:20]:
			pattern = lines[x[1]] if x[1] is not None and x[1] < len(lines) else None
			tally.add_mismatch(where=label, kind=kind, problem="check_files", path=p,
							   orig=x, rust=y, orig_pattern=pattern)
	if list(orig.match_files(paths)) != list(mine.match_files(paths)):
		tally.add_mismatch(where=label, kind=kind, problem="match_files")
	# Camino de una sola ruta (match_file -> backend.match_file) en una muestra.
	for p in paths[:: max(1, len(paths) // 200)]:
		if orig.match_file(p) != mine.match_file(p):
			tally.add_mismatch(where=label, kind=kind, problem="match_file", path=p)
			break


# ---------------------------------------------------------------------------
# Guardián: pathspec original en otro proceso, con límite de tiempo
# ---------------------------------------------------------------------------
# El motor `re` de Python puede tardar un tiempo exponencial con ciertos
# patrones (backtracking catastrófico). Para que eso no bloquee las pruebas, el
# lado "original" de los casos pequeños se calcula en un proceso aparte.

def _orig_worker(conn) -> None:
	import warnings
	warnings.simplefilter("ignore")
	while True:
		msg = conn.recv()
		if msg is None:
			return
		kind, lines, paths = msg
		spec, err = build(kind, lines, "orig")
		if err:
			conn.send(("error", err))
			continue
		try:
			conn.send(("ok", [(r.include, r.index) for r in spec.check_files(paths)]))
		except Exception as e:  # noqa: BLE001
			conn.send(("error", f"{type(e).__name__}: {e}"))


class OrigGuard:
	def __init__(self, timeout: float) -> None:
		self.timeout = timeout
		self._start()

	def _start(self) -> None:
		import multiprocessing as mp
		self.conn, child = mp.Pipe()
		self.proc = mp.get_context("spawn").Process(target=_orig_worker, args=(child,), daemon=True)
		self.proc.start()

	def check(self, kind: str, lines: list[str], paths: list[str]):
		"""("ok", resultados) | ("error", mensaje) | ("timeout", None)."""
		self.conn.send((kind, lines, paths))
		if self.conn.poll(self.timeout):
			return self.conn.recv()
		self.proc.terminate()
		self.proc.join()
		self._start()
		return ("timeout", None)

	def close(self) -> None:
		try:
			self.conn.send(None)
		except Exception:  # noqa: BLE001
			pass


def compare_guarded(tally: Tally, guard: OrigGuard, label: str, kind: str,
					lines: list[str], paths: list[str], timeouts: list) -> None:
	"""Como compare(), pero el lado original corre en el proceso guardián."""
	status, orig = guard.check(kind, lines, paths)
	mine, err_m = build(kind, lines, "rust")
	if status == "timeout":
		rust = [(r.include, r.index) for r in mine.check_files(paths)] if mine else err_m
		timeouts.append({"where": label, "kind": kind, "patterns": lines, "paths": paths,
						 "pathspec": f"sin respuesta en {guard.timeout:.0f} s", "rust": rust})
		return
	if status == "error" or err_m:
		o = orig if status == "error" else None
		if (o or "").split(":")[0] != (err_m or "").split(":")[0]:
			tally.add_mismatch(where=label, kind=kind, problem="excepción distinta", orig=o, rust=err_m)
		return
	if isinstance(mine._backend, pathspec_rs.RustBackend):
		tally.rust_specs += 1
	else:
		tally.fallback_specs += 1
	b = [(r.include, r.index) for r in mine.check_files(paths)]
	tally.checked += len(paths)
	if orig != b:
		for p, x, y in zip(paths, orig, b):
			if x != y:
				tally.add_mismatch(where=label, kind=kind, problem="check_files", path=p,
								   orig=x, rust=y, patterns=lines[:10])


# ---------------------------------------------------------------------------
# Conjuntos de datos
# ---------------------------------------------------------------------------

def run_real_repos(tally: Tally, quick: bool, info: dict, shard=(0, 1)) -> list[str]:
	"""Cada repo real con su propio .gitignore. Devuelve una muestra de rutas."""
	sample: list[str] = []
	base = TESTDATA / "real_repos"
	if not base.exists():
		print("  (no hay testdata/real_repos)")
		return sample
	rng = random.Random(7)
	git_info = {}
	for repo in sorted(p for p in base.iterdir() if p.is_dir())[shard[0]::shard[1]]:
		lines = read_lines(repo / "gitignore.txt") if (repo / "gitignore.txt").exists() else []
		files = read_paths(repo / "files.txt")
		dirs = [d + "/" for d in read_paths(repo / "dirs.txt")]
		paths = files + dirs
		if quick:
			paths = rng.sample(paths, min(len(paths), 20_000))
		t0 = time.perf_counter()
		for kind in ("pathspec", "basic", "gitignore"):
			compare(tally, f"real_repos/{repo.name}", kind, lines, paths)
		print(f"  {repo.name:28} {len(lines):5} líneas  {len(paths):8,} rutas  {time.perf_counter() - t0:6.1f}s")
		sample += rng.sample(paths, min(len(paths), 1_500))

		# Informativo: ¿coincide pathspec (solo .gitignore raíz) con git?
		gi_file = repo / "git_ignored_files.txt"
		if gi_file.exists():
			git_ignored = set(read_paths(gi_file))
			spec = pathspec_rs.GitIgnoreSpec.from_lines(lines)
			ours = {f for f in files if spec.match_file(f)}
			git_info[repo.name] = {
				"files": len(files),
				"git_ignored": len(git_ignored & set(files)),
				"pathspec_root_only_ignored": len(ours),
				"git_only": sorted(git_ignored & set(files) - ours)[:10],
				"pathspec_only": sorted(ours - git_ignored)[:10],
				"note": "git aplica también .gitignore anidados; pathspec solo el raíz",
			}
	info["git_vs_pathspec_dirty"] = git_info
	return sample


def corpus_sample() -> list[str]:
	"""La misma muestra de rutas que usa la pasada completa, sin comparar los repos."""
	rng = random.Random(7)
	sample: list[str] = []
	base = TESTDATA / "real_repos"
	for repo in sorted(p for p in base.iterdir() if p.is_dir()) if base.exists() else []:
		paths = read_paths(repo / "files.txt") + [d + "/" for d in read_paths(repo / "dirs.txt")]
		sample += rng.sample(paths, min(len(paths), 1_500))
	return sample


def run_corpus(tally: Tally, sample: list[str], quick: bool, guard: "OrigGuard", info: dict,
			   shard=(0, 1)) -> None:
	"""Cada .gitignore del corpus contra una muestra de rutas reales mezcladas."""
	base = TESTDATA / "gitignore_corpus"
	if not base.exists():
		print("  (no hay testdata/gitignore_corpus)")
		return
	files = sorted(p for p in base.rglob("*") if p.is_file() and p.suffix == ".gitignore" or p.name == ".gitignore")
	if quick:
		files = files[::5]
	files = files[shard[0]::shard[1]]
	paths = sample[:6_000] if sample else []
	t0 = time.perf_counter()
	for i, f in enumerate(files, 1):
		lines = read_lines(f)
		# Con miles de líneas, pathspec "simple" tarda minutos con 6.000 rutas:
		# se reduce la muestra para no confundir lentitud con un cuelgue.
		use = paths if len(lines) <= 2_000 else paths[:300]
		for kind in ("pathspec", "basic", "gitignore"):
			compare_guarded(tally, guard, f"corpus/{f.relative_to(base).as_posix()}", kind, lines,
							use, info.setdefault("pathspec_timeouts", []))
		if i % 100 == 0:
			print(f"  {i}/{len(files)} .gitignore ({time.perf_counter() - t0:.0f}s)")
	print(f"  {len(files)} .gitignore x {len(paths):,} rutas")


def run_edge_cases(tally: Tally, info: dict, guard: "OrigGuard") -> None:
	base = TESTDATA / "edge_cases"
	cases_file = base / "cases.jsonl"
	if not cases_file.exists():
		print("  (no hay testdata/edge_cases/cases.jsonl)")
		return
	git_disagree = []
	timeouts = info.setdefault("pathspec_timeouts", [])
	n = 0
	for line in cases_file.read_text(encoding="utf-8").split("\n"):
		if not line.strip():
			continue
		case = json.loads(line)
		n += 1
		path = case["path"] + ("/" if case.get("is_dir") and not case["path"].endswith("/") else "")
		lines = case["patterns"]
		before = len(timeouts)
		for kind in ("pathspec", "basic", "gitignore"):
			compare_guarded(tally, guard, f"edge/{case['id']}", kind, lines, [path], timeouts)
		if len(timeouts) > before:
			timeouts[-1]["git_ignored"] = case.get("git_ignored")
			continue
		# Informativo: pathspec (GitIgnoreSpec) frente a git.
		spec, err = build("gitignore", lines, "orig")
		if spec is not None and "git_ignored" in case:
			ps = bool(spec.match_file(path))
			if ps != bool(case["git_ignored"]):
				git_disagree.append({"id": case["id"], "patterns": lines, "path": path,
									 "git": case["git_ignored"], "pathspec": ps,
									 "note": case.get("note")})
	info["edge_cases"] = n
	info["pathspec_vs_git_disagreements"] = git_disagree
	print(f"  {n} casos; pathspec no coincide con git en {len(git_disagree)}")


def run_wildmatch(tally: Tally, info: dict, guard: "OrigGuard") -> None:
	f = TESTDATA / "edge_cases" / "wildmatch.jsonl"
	if not f.exists():
		print("  (no hay wildmatch.jsonl)")
		return
	n = 0
	for line in f.read_text(encoding="utf-8").split("\n"):
		if not line.strip():
			continue
		case = json.loads(line)
		n += 1
		for kind in ("pathspec", "basic", "gitignore"):
			compare_guarded(tally, guard, f"wildmatch/{case.get('id')}", kind, [case["pattern"]],
							[case["text"]], info.setdefault("pathspec_timeouts", []))
	info["wildmatch_cases"] = n
	print(f"  {n} casos")


def run_api_edges(tally: Tally) -> None:
	"""Entradas raras de la API: separadores, PathLike, surrogates, no-str."""
	import os
	import pathlib

	lines = ["*.log", "!keep.log", "build/", "/root.txt", "**/tmp/**", "ünï*"]
	paths = [
		"a.log", "keep.log", "x/keep.log", "build/a", "src/build/b", "root.txt", "x/root.txt",
		"tmp/a", "a/tmp/b/c", "ünïcode.txt", "C:\\dir\\a.log", ".\\a.log", "./a.log", "/a.log",
		"//a.log", "a\\b/c.log", "", "/", ".", "./", "bad\udcff.log", "nul\x00.log", "line\n.log",
		"a.log\n", "trailing.log/", "ẞ.log", "x" * 5000 + ".log",
	]
	for seps in (None, (), ["\\"], ["/"], ["\\", "/"], ["::"], ["\\", "a"]):
		for kind in ("pathspec", "basic", "gitignore"):
			orig, _ = build(kind, lines, "orig")
			mine, _ = build(kind, lines, "rust")
			a = [(r.file, r.include, r.index) for r in orig.check_files(paths, seps)]
			b = [(r.file, r.include, r.index) for r in mine.check_files(paths, seps)]
			tally.checked += len(paths)
			if a != b:
				tally.add_mismatch(where=f"api seps={seps!r}", kind=kind, problem="check_files",
								   diff=[(x, y) for x, y in zip(a, b) if x != y][:5])
			if list(orig.match_files(paths, seps)) != list(mine.match_files(paths, seps)):
				tally.add_mismatch(where=f"api seps={seps!r}", kind=kind, problem="match_files")
			if list(orig.match_files(paths, seps, negate=True)) != list(mine.match_files(paths, seps, negate=True)):
				tally.add_mismatch(where=f"api seps={seps!r}", kind=kind, problem="match_files negate")
	# PathLike y str subclases mezclados con str normales.
	class S(str):
		pass

	mixed = [pathlib.PurePosixPath("a.log"), S("keep.log"), "b.log", pathlib.PureWindowsPath("x\\a.log")]
	for kind in ("pathspec", "basic", "gitignore"):
		orig, _ = build(kind, lines, "orig")
		mine, _ = build(kind, lines, "rust")
		if list(orig.match_files(mixed)) != list(mine.match_files(mixed)):
			tally.add_mismatch(where="api mixed types", kind=kind, problem="match_files")
	# Errores: bytes y None deben fallar igual.
	for bad in ([b"a.log"], [None], ["a.log", 3]):
		for kind in ("pathspec", "basic", "gitignore"):
			orig, _ = build(kind, lines, "orig")
			mine, _ = build(kind, lines, "rust")
			def run(spec):
				try:
					return ("ok", list(spec.match_files(bad)))
				except Exception as e:  # noqa: BLE001
					return ("err", type(e).__name__)
			if run(orig) != run(mine):
				tally.add_mismatch(where=f"api bad input {bad!r}", kind=kind,
								   problem="excepción", orig=run(orig), rust=run(mine))
	# Iterable que falla a mitad: deben salir los mismos elementos antes del error.
	def gen():
		yield "a.log"
		yield "b.txt"
		yield "c.log"
		raise OSError("fallo a mitad")
	for kind in ("pathspec", "basic", "gitignore"):
		out = {}
		for impl in ("orig", "rust"):
			spec, _ = build(kind, lines, impl)
			got = []
			try:
				for f in spec.match_files(gen()):
					got.append(f)
			except OSError as e:
				got.append(f"OSError:{e}")
			out[impl] = got
		if out["orig"] != out["rust"]:
			tally.add_mismatch(where="api failing iterator", kind=kind, problem="orden/errores", **out)
	print("  entradas raras de la API comprobadas")


def main() -> int:
	ap = argparse.ArgumentParser()
	ap.add_argument("--quick", action="store_true", help="muestras más pequeñas")
	ap.add_argument("--parallel-min", type=int, default=None)
	ap.add_argument("--part", choices=("all", "repos", "corpus", "edges"), default="all")
	ap.add_argument("--shard", default="0/1", help="i/n: solo la porción i de n de repos o corpus")
	ap.add_argument("--report", type=Path, default=REPORT)
	args = ap.parse_args()
	shard = tuple(int(x) for x in args.shard.split("/"))
	if args.parallel_min is not None:
		pathspec_rs.set_parallel_min(args.parallel_min)

	tally = Tally()
	info: dict = {}
	guard = OrigGuard(timeout=10.0)
	corpus_guard = OrigGuard(timeout=300.0)
	steps = []
	if args.part in ("all", "repos"):
		steps.append(("Repos reales", lambda: run_real_repos(tally, args.quick, info, shard)))
	if args.part in ("all", "edges"):
		steps += [
			("API: entradas raras", lambda: run_api_edges(tally)),
			("Casos límite (oráculo git)", lambda: run_edge_cases(tally, info, guard)),
			("wildmatch de git", lambda: run_wildmatch(tally, info, guard)),
		]
	if args.part in ("all", "corpus"):
		steps.append(("Corpus de .gitignore",
					  lambda: run_corpus(tally, corpus_sample(), args.quick, corpus_guard, info, shard)))
	for name, fn in steps:
		print(f"== {name}")
		try:
			fn()
		except Exception:  # noqa: BLE001
			traceback.print_exc()
			tally.errors.append({"step": name, "trace": traceback.format_exc()})

	guard.close()
	corpus_guard.close()
	report = {
		"paths_checked": tally.checked,
		"specs_rust": tally.rust_specs,
		"specs_fallback": tally.fallback_specs,
		"mismatches": tally.mismatches,
		"errors": tally.errors,
		**info,
	}
	args.report.write_text(json.dumps(report, indent=1, ensure_ascii=False), encoding="utf-8")
	print()
	print(f"Rutas comparadas: {tally.checked:,} | specs con Rust: {tally.rust_specs} | "
		  f"specs en modo original: {tally.fallback_specs}")
	print(f"DIFERENCIAS: {len(tally.mismatches)} | errores del arnés: {len(tally.errors)} | "
		  f"casos en que pathspec original se colgó: {len(info.get('pathspec_timeouts', []))}")
	print(f"Informe: {args.report}")
	return 0 if not tally.mismatches and not tally.errors else 1


if __name__ == "__main__":
	sys.exit(main())
