"""Solo los casos límite (oráculo git) y wildmatch, con el guardián de tiempo."""
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
import differential as D  # noqa: E402

if __name__ == "__main__":
	import warnings
	warnings.simplefilter("ignore")
	t, info = D.Tally(), {}
	g = D.OrigGuard(timeout=10.0)
	D.run_edge_cases(t, info, g)
	D.run_wildmatch(t, info, g)
	g.close()
	out = Path(__file__).parent / "edge_report.json"
	out.write_text(json.dumps({"mismatches": t.mismatches, **info}, indent=1, ensure_ascii=False), encoding="utf-8")
	print(f"rutas={t.checked} | specs Rust={t.rust_specs} | modo original={t.fallback_specs} | "
		  f"DIFERENCIAS={len(t.mismatches)} | pathspec colgado={len(info.get('pathspec_timeouts', []))}")
	print(f"pathspec != git en {len(info.get('pathspec_vs_git_disagreements', []))} de {info.get('edge_cases')} casos")
	print(json.dumps(t.mismatches[:6], ensure_ascii=False, indent=1)[:3000])
