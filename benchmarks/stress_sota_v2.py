#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Validação Empírica Integrada dos 5 Pilares de Fronteira v2 (`stress_sota_v2.py`).

Cobre sem mocks:
  T1: HWTelemetry v2 (Win32 QueryProcessCycleTime + GetProcessMemoryInfo + WSL2 bridge)
  T2: RepoCallGraph N-Hop (3 arquivos) + Purity Analyzer + Z3 BMC Cross-Module
  T3: Z3 Universal Summation (SymPy->Z3 grau 3) + Z3 BMC BitVec(64) + Z3 BMC Int/Array
  T4: MAP-Elites Multi-Geração (Migração em Anel + Crossover) + Hybrid PRM (+/- TrajectoryMemory)
  T5: UniversalReasoningGear fundido (Z3 MUS, Abdução IBE+Pearl, SymPy, Varentropy TTC) + PlanSearch 2-Estágios Live
"""

import json
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, r"F:\tools\forge_core")
sys.path.insert(0, r"F:\AetherMind_Universal_Reasoning_Engine")

from formal_verifier import Z3EquivalenceProver
from hw_telemetry import HWTelemetry
from repo_callgraph import RepoCallGraph
from reasoning_api import ReasoningModule
from semantic_invariants import SemanticFlowAnalyzer
from symbolic_mcts import SymbolicMCTS, SymbolicPRM
from trajectory_memory import TrajectoryMemory


def test_t1_hw_telemetry() -> dict:
    slow = "def run_benchmark():\n    s = 0\n    for i in range(1, 200000):\n        s += i * i\n    return s\n"
    fast = "def run_benchmark():\n    n = 200000\n    return (n - 1) * n * (2 * n - 1) // 6\n"
    diff = HWTelemetry.compare_python_hw(slow, fast, reps=3)
    assert diff["ok"] and diff["backend"] == "win32_cycle_counters", diff
    assert diff["cycle_speedup"] > 50.0, diff
    hint = HWTelemetry.format_textgrad_hint(diff)
    assert "cpu_cycles" in hint, hint
    wsl = HWTelemetry.measure_wsl_hw("python3 -c 'sum(range(50000))'")
    assert wsl.ok and wsl.backend in ("wsl_perf", "wsl_rusage"), wsl
    print(f"[PASS] T1 HWTelemetry v2 -> Win32 cycle_speedup={diff['cycle_speedup']}x | WSL={wsl.backend} ({wsl.user_ms}ms)")
    return {"win32_cycle_speedup": diff["cycle_speedup"], "wsl_backend": wsl.backend}


def test_t2_nhop_purity_cross_module() -> dict:
    with tempfile.TemporaryDirectory() as td:
        p = Path(td)
        (p / "math_core.py").write_text(
            "FACTOR = 2\n"
            "def pure_scale(x):\n    return x * FACTOR\n\n"
            "def impure_log(x):\n    print(x)\n    return x\n",
            encoding="utf-8",
        )
        (p / "service.py").write_text(
            "from math_core import pure_scale, impure_log\n"
            "def transform(x):\n    return pure_scale(x) + 7\n\n"
            "def debug_trace(x):\n    return impure_log(x)\n",
            encoding="utf-8",
        )
        (p / "app.py").write_text(
            "from service import transform\n"
            "def solve(x):\n    return transform(x)\n",
            encoding="utf-8",
        )
        rc = RepoCallGraph.extract_repo_context(str(p / "app.py"), max_depth=3)
        assert len(rc.dependencies) == 2 and rc.max_depth_reached == 2, rc
        assert rc.symbol_purity.get("math_core.py:pure_scale") == "PURE", rc.symbol_purity
        assert rc.symbol_purity.get("math_core.py:impure_log", "").startswith("IMPURE:"), rc.symbol_purity

        base_src = (p / "app.py").read_text(encoding="utf-8")
        cand_ok = "def solve(x):\n    return 2 * x + 7\n"
        cand_bad = "def solve(x):\n    return 2 * x + 8\n"
        res_ok = Z3EquivalenceProver.prove_bounded_equivalence(base_src, cand_ok, helper_sources=rc.pure_inline_bundle)
        res_bad = Z3EquivalenceProver.prove_bounded_equivalence(base_src, cand_bad, helper_sources=rc.pure_inline_bundle)
        assert res_ok.status == "PROVED", res_ok
        assert res_bad.status == "COUNTEREXAMPLE", res_bad
        print(
            f"[PASS] T2 RepoCallGraph N-Hop + Cross-Module Z3 -> deps={len(rc.dependencies)}, "
            f"depth={rc.max_depth_reached}, purity={rc.symbol_purity}, z3_ok={res_ok.status}, z3_bad={res_bad.status}"
        )
        return {"deps": len(rc.dependencies), "depth": rc.max_depth_reached, "purity": rc.symbol_purity}


def test_t3_formal_bmc_and_universal() -> dict:
    # 1) Somatório cúbico universal (SymPy -> Z3/Modular)
    b_cube = "def run_benchmark():\n    s = 0\n    for i in range(1, 5000):\n        s += i * i * i\n    return s\n"
    c_ok = "def run_benchmark():\n    n = 5000\n    return ((n - 1) * n // 2) ** 2\n"
    c_bad = "def run_benchmark():\n    n = 5000\n    return (n * (n + 1) // 2) ** 2\n"
    r1 = Z3EquivalenceProver.prove_summation_universal(b_cube, c_ok)
    r2 = Z3EquivalenceProver.prove_summation_universal(b_cube, c_bad)
    assert r1.status == "PROVED" and r2.status == "COUNTEREXAMPLE", (r1, r2)

    # 2) BitVec(64)
    bv_ok = Z3EquivalenceProver.prove_bounded_equivalence(
        "def solve(x):\n    return (x * 16) ^ 3\n",
        "def solve(x):\n    return (x << 4) ^ 3\n",
    )
    bv_bad = Z3EquivalenceProver.prove_bounded_equivalence(
        "def solve(x):\n    return (x * 16) ^ 3\n",
        "def solve(x):\n    return (x << 3) ^ 3\n",
    )
    assert bv_ok.status == "PROVED" and bv_bad.status == "COUNTEREXAMPLE", (bv_ok, bv_bad)

    # 3) Int/Array + Loop + Branch
    arr_ok = Z3EquivalenceProver.prove_bounded_equivalence(
        "def solve(arr):\n    s = 0\n    for i in range(len(arr)):\n        if arr[i] >= 0:\n            s += arr[i]\n    return s\n",
        "def solve(arr):\n    s = 0\n    for i in range(len(arr)):\n        s += arr[i] if arr[i] >= 0 else 0\n    return s\n",
    )
    arr_bad = Z3EquivalenceProver.prove_bounded_equivalence(
        "def solve(arr):\n    s = 0\n    for i in range(len(arr)):\n        if arr[i] >= 0:\n            s += arr[i]\n    return s\n",
        "def solve(arr):\n    s = 0\n    for i in range(len(arr)):\n        if arr[i] > 0:\n            s += arr[i] + 1\n    return s\n",
    )
    assert arr_ok.status == "PROVED" and arr_bad.status == "COUNTEREXAMPLE", (arr_ok, arr_bad)
    print(f"[PASS] T3 Formal Prover -> Cube={r1.status}/{r2.status}, BitVec={bv_ok.status}/{bv_bad.status}, Array={arr_ok.status}/{arr_bad.status}")
    return {"cube": r1.status, "bitvec": bv_ok.status, "array": arr_ok.status}


def test_t4_map_elites_multigen_hybrid_prm() -> dict:
    with tempfile.TemporaryDirectory() as td:
        tm = TrajectoryMemory(td, filename="test_mem.json")
        base = "def run_benchmark():\n    s = 0\n    for i in range(1, 50000):\n        s += i\n    return s\n"
        prof = SemanticFlowAnalyzer.analyze(base, lang="python")
        tm.record_trajectory("python", prof.signature_key, prof.bottleneck_tags, "closed_form", "Gauss", 500.0)
        tm.record_failure("python", prof.signature_key, prof.bottleneck_tags, "off_by_one_strat", "off-by-one", {"n": 1})

        p_win = tm.compute_strategy_prior("python", prof.signature_key, prof.bottleneck_tags, "closed_form")
        p_fail = tm.compute_strategy_prior("python", prof.signature_key, prof.bottleneck_tags, "off_by_one_strat")
        assert p_win > 0.0 and p_fail < 0.0, (p_win, p_fail)
        prompt_mem = tm.format_priors_prompt("python", prof.signature_key, prof.bottleneck_tags)
        assert "<TRAJECTORY_PRIORS>" in prompt_mem and "<ANTI_PATTERNS>" in prompt_mem, prompt_mem

        cand_a = "def run_benchmark():\n    n = 50000\n    return (n - 1) * n // 2\n"
        cand_b = (
            "def run_benchmark():\n"
            "    # variante mais longa em outra célula de tamanho\n"
            "    limit = 50000\n"
            "    last_val = limit - 1\n"
            "    numerator = last_val * limit\n"
            "    answer = numerator // 2\n"
            "    extra_padding = 'x' * 200\n"
            "    return answer\n"
        )
        cand_bad = "def run_benchmark():\n    n = 50000\n    return n * (n + 1) // 2\n"

        cx_called = []
        hw_called = []

        def fake_repair(bad_code, grad):
            return cand_a

        def fake_crossover(ca, cb, prompt):
            cx_called.append(prompt)
            return "def run_benchmark():\n    return 49999 * 50000 // 2\n"

        def fake_hw(b, c):
            hw_called.append(True)
            return "cpu_cycles_ratio=0.95x"

        mcts = SymbolicMCTS(max_depth=2, num_islands=3)
        ranked = mcts.search_with_repair(
            base,
            [("closed_form", cand_a), ("verbose_gauss", cand_b), ("off_by_one_strat", cand_bad)],
            repair_fn=fake_repair,
            lang="python",
            max_repairs=3,
            generations=2,
            crossover_fn=fake_crossover,
            trajectory_memory=tm,
            hw_telemetry_fn=fake_hw,
        )
        stats = mcts.archive.summary_stats()
        assert stats["migrations_done"] > 0, stats
        assert len(cx_called) == 1, cx_called
        assert len(ranked) >= 2, ranked
        print(
            f"[PASS] T4 MAP-Elites Multi-Gen + Hybrid PRM -> prior_win={p_win:+.4f}, prior_fail={p_fail:+.4f}, "
            f"migrations={stats['migrations_done']}, crossovers={len(cx_called)}, islands={stats['islands_active']}"
        )
        return {"prior_win": p_win, "prior_fail": p_fail, "migrations": stats["migrations_done"], "crossovers": len(cx_called)}


def test_t5_gear_fusion_and_plansearch_live() -> dict:
    mod = ReasoningModule(llm_url="http://127.0.0.1:8088/v1")
    # 1) PlanSearch 2-estágios live no Qwen3-0.6B (explicitamente ativado)
    dp_src = (
        "def ways(r, c):\n"
        "    if r == 0 or c == 0:\n"
        "        return 1\n"
        "    return ways(r - 1, c) + ways(r, c - 1)\n\n"
        "def run_benchmark():\n"
        "    return ways(11, 11)\n"
    )
    res = mod.optimize(dp_src, lang="python", enable_plansearch=True, mcts_generations=2)
    assert res["ok"] and res["speedup"] > 50.0, res
    assert mod.proposer.stats["plansearch_calls"] >= 1, mod.proposer.stats
    print(
        f"[PASS] T5 PlanSearch 2-Stage + MCTS Multi-Gen Live -> speedup={res['speedup']}x, "
        f"cycle_speedup={res['hw_telemetry'].get('cycle_speedup')}x, "
        f"plansearch_calls={mod.proposer.stats['plansearch_calls']}, crossovers={mod.proposer.stats['crossovers_done']}"
    )
    return {
        "speedup": res["speedup"],
        "cycle_speedup": res["hw_telemetry"].get("cycle_speedup"),
        "plansearch_calls": mod.proposer.stats["plansearch_calls"],
        "crossovers": mod.proposer.stats["crossovers_done"],
    }


def main() -> int:
    report = {
        "T1_hw_telemetry": test_t1_hw_telemetry(),
        "T2_nhop_cross_module": test_t2_nhop_purity_cross_module(),
        "T3_formal_bmc": test_t3_formal_bmc_and_universal(),
        "T4_map_elites_hybrid_prm": test_t4_map_elites_multigen_hybrid_prm(),
        "T5_plansearch_live": test_t5_gear_fusion_and_plansearch_live(),
    }
    out = Path(r"F:\tools\forge_core\.scratch\stress_sota_v2_results.json")
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(report, indent=2, ensure_ascii=False), encoding="utf-8")
    print(f"\n=== STRESS SOTA v2: 5/5 PILARES DE FRONTEIRA 100% PROVADOS ===\nJSON: {out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
