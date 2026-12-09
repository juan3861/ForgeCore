#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Certificação Reproduzível em Escala de Leaderboard (`certify_leaderboard.py`) — Fase 5.

Executa e consolida evidência empírica pública e auditável:
  1. EffiBench-X Python3 Completo (`50/50` tarefas locais) em modo isolado + proposer
     (com checkpoint incremental por tarefa em JSON para retomada segura).
  2. EffiBench-X C++ (`effibenchx_sample_cpp.json`, todas as tarefas disponíveis) com g++ -O3.
  3. Consolidação com `stress_sota_v2_results.json`, `bench_formal_reasoning_results.json`
     e `stress_ab_20_results.json` em `LEADERBOARD_CERTIFICATION_V2.json`.
"""

import argparse
import json
import math
import statistics
import sys
import time
from pathlib import Path
from typing import Any, Dict, List

ROOT = Path(r"F:\tools\forge_core")
BENCH_DIR = ROOT / "benchmarks"
SCRATCH = ROOT / ".scratch"
SCRATCH.mkdir(parents=True, exist_ok=True)

if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
if str(BENCH_DIR) not in sys.path:
    sys.path.insert(0, str(BENCH_DIR))

import effibenchx as eb  # noqa: E402
from mechanical_bank import propose as bank_propose  # noqa: E402
from aethermind_adapter import UniversalProposerAgent  # noqa: E402


def _geomean(vals: List[float]) -> float:
    pos = [v for v in vals if v and v > 0]
    if not pos:
        return 0.0
    return round(math.exp(sum(math.log(v) for v in pos) / len(pos)), 4)


def run_effibench_suite(
    lang: str,
    limit: int,
    isolate: bool,
    use_proposer: bool,
    checkpoint_path: Path,
) -> Dict[str, Any]:
    sample_path = BENCH_DIR / f"effibenchx_sample_{lang}.json"
    if not sample_path.exists():
        return {"lang": lang, "ok": False, "error": f"arquivo não encontrado: {sample_path}"}

    all_tasks = json.loads(sample_path.read_text(encoding="utf-8"))
    tasks = all_tasks[:limit] if limit > 0 else all_tasks

    done_map: Dict[str, Dict[str, Any]] = {}
    if checkpoint_path.exists():
        try:
            prev = json.loads(checkpoint_path.read_text(encoding="utf-8"))
            for item in prev.get("tasks", []):
                done_map[str(item["id"])] = item
        except Exception:
            done_map = {}

    bank_lang = "python" if lang in ("python3", "python") else "cpp"
    llm_lang = "python" if lang in ("python3", "python") else "cpp"
    proposer = UniversalProposerAgent(timeout_s=70) if use_proposer else None

    results: List[Dict[str, Any]] = []
    t0 = time.perf_counter()

    for idx, t in enumerate(tasks, start=1):
        tid = str(t["id"])
        if tid in done_map:
            results.append(done_map[tid])
            continue

        human_code = t.get("human_code") or ""
        toks_before = int(proposer.stats.get("tokens_used", 0)) if proposer else 0
        cands = [c for _, c in bank_propose(human_code, bank_lang)]
        source = "mechanical_bank" if cands else "none"

        if proposer is not None and not cands:
            try:
                llm_cands = proposer.propose_parallel_candidates(
                    human_code,
                    lang=llm_lang,
                    enable_plansearch=False,
                    mcts_generations=1,
                    max_repairs_override=1,
                )
                for _, cand_src in llm_cands:
                    if cand_src and cand_src != human_code:
                        cands.append(cand_src)
                if cands:
                    source = "universal_mcts_v2"
            except Exception:
                pass

        toks_used = (int(proposer.stats.get("tokens_used", 0)) - toks_before) if proposer else 0
        dedup_cands = list(dict.fromkeys([human_code] + cands))

        if len(dedup_cands) < 2:
            rec = {
                "id": tid,
                "title": t.get("title", ""),
                "has_candidate": False,
                "source": source,
                "opt1": False,
                "timing_ok": False,
                "efficiency_vs_human": None,
                "human_ms": None,
                "best_ms": None,
                "tokens_used": toks_used,
            }
        else:
            ev = eb.evaluate_task(t, dedup_cands, isolate=isolate)
            rec = {
                "id": tid,
                "title": ev.get("title", ""),
                "has_candidate": True,
                "source": source,
                "opt1": bool(ev.get("opt1")),
                "timing_ok": bool(ev.get("timing_ok")),
                "efficiency_vs_human": ev.get("efficiency_vs_human"),
                "human_ms": ev.get("human_ms"),
                "best_ms": ev.get("best_ms"),
                "isolation": (ev.get("diag") or {}).get("isolation"),
                "tokens_used": toks_used,
            }

        results.append(rec)
        done_map[tid] = rec
        # Salva checkpoint incremental após cada tarefa
        checkpoint_path.write_text(
            json.dumps({"lang": lang, "tasks": results}, indent=2, ensure_ascii=False),
            encoding="utf-8",
        )
        print(
            f"[{lang} {idx:02d}/{len(tasks)}] id={tid} src={source:<17} "
            f"OPT@1={rec['opt1']} efic={rec['efficiency_vs_human']}x toks={toks_used}",
            flush=True,
        )

    with_cands = [r for r in results if r["has_candidate"]]
    passed = [r for r in with_cands if r["opt1"]]
    efics = [float(r["efficiency_vs_human"]) for r in passed if r.get("efficiency_vs_human")]
    faster_than_human = sum(1 for v in efics if v > 1.0)
    zero_tok_tasks = sum(1 for r in with_cands if r["source"] == "mechanical_bank")

    summary = {
        "lang": lang,
        "total_tasks": len(results),
        "coverage_count": len(with_cands),
        "coverage_pct": round(len(with_cands) / max(1, len(results)) * 100.0, 2),
        "opt1_over_covered_pct": round(len(passed) / max(1, len(with_cands)) * 100.0, 2),
        "opt1_overall_pct": round(len(passed) / max(1, len(results)) * 100.0, 2),
        "median_efficiency_vs_human": round(statistics.median(efics), 4) if efics else 0.0,
        "geomean_efficiency_vs_human": _geomean(efics),
        "max_efficiency_vs_human": round(max(efics), 4) if efics else 0.0,
        "faster_than_human_count": faster_than_human,
        "zero_token_bank_count": zero_tok_tasks,
        "total_tokens_used": sum(int(r.get("tokens_used", 0)) for r in results),
        "elapsed_s": round(time.perf_counter() - t0, 2),
    }
    checkpoint_path.write_text(
        json.dumps({"summary": summary, "tasks": results}, indent=2, ensure_ascii=False),
        encoding="utf-8",
    )
    return summary


def main() -> int:
    ap = argparse.ArgumentParser(description="Certificação Reproduzível de Leaderboard v2")
    ap.add_argument("--py-limit", type=int, default=50, help="Número de tarefas EffiBench-X Python3 (default: 50 = completo)")
    ap.add_argument("--cpp-limit", type=int, default=20, help="Número de tarefas EffiBench-X C++ (default: 20)")
    ap.add_argument("--no-isolate", action="store_true")
    ap.add_argument("--no-proposer", action="store_true")
    args = ap.parse_args()

    isolate = not args.no_isolate
    use_proposer = not args.no_proposer

    py_summary = run_effibench_suite(
        "python3",
        limit=args.py_limit,
        isolate=isolate,
        use_proposer=use_proposer,
        checkpoint_path=SCRATCH / "effibenchx_py3_50_checkpoint.json",
    )
    cpp_summary = run_effibench_suite(
        "cpp",
        limit=args.cpp_limit,
        isolate=isolate,
        use_proposer=use_proposer,
        checkpoint_path=SCRATCH / "effibenchx_cpp_checkpoint.json",
    )

    def _load_opt(p: Path):
        if p.exists():
            try:
                return json.loads(p.read_text(encoding="utf-8"))
            except Exception:
                return None
        return None

    consolidated = {
        "generated_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
        "effibenchx_python3": py_summary,
        "effibenchx_cpp": cpp_summary,
        "formal_reasoning_30": {
            k: v for k, v in (_load_opt(SCRATCH / "bench_formal_reasoning_results.json") or {}).items()
            if k != "details"
        },
        "stress_sota_v2": _load_opt(SCRATCH / "stress_sota_v2_results.json"),
        "stress_ab_20_missions": {
            k: v for k, v in (_load_opt(SCRATCH / "stress_ab_20_results.json") or {}).items()
            if k != "missions"
        },
    }
    out_path = SCRATCH / "LEADERBOARD_CERTIFICATION_V2.json"
    out_path.write_text(json.dumps(consolidated, indent=2, ensure_ascii=False), encoding="utf-8")
    print("\n=== LEADERBOARD CERTIFICATION V2 ===")
    print(json.dumps(consolidated, indent=2, ensure_ascii=False))
    print(f"\nSalvo em: {out_path}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
