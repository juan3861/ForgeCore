#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Validação Empírica Integrada dos 6 Pilares do Módulo de Raciocínio:
  1. RepoCallGraph (Multi-Arquivo Python & C++) + UniversalSlicer
  2. Z3EquivalenceProver (PROVED / COUNTEREXAMPLE / Lógica) + PropertyFuzzer
  3. SymbolicMCTS Multi-Profundidade + MAPElitesArchive + Contra-exemplo Z3 no TextGrad
  4. SemanticFlowAnalyzer (DP 2D, Grafos, String) + HWTelemetry (tracemalloc + Assembly)
  5. Bateria Live no Qwen3-0.6B (:8088) em DP 2D, String e Multi-Arquivo
"""

import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(r"F:\tools\forge_core")
os.chdir(ROOT)
sys.path.insert(0, str(ROOT))

from repo_callgraph import RepoCallGraph  # noqa: E402
from universal_slicer import extract_hot_slice  # noqa: E402
from formal_verifier import Z3EquivalenceProver, PropertyFuzzer, HAS_Z3  # noqa: E402
from semantic_invariants import SemanticFlowAnalyzer  # noqa: E402
from symbolic_mcts import MAPElitesArchive, SymbolicMCTS, SymbolicPRM  # noqa: E402
from hw_telemetry import HWTelemetry  # noqa: E402
from aethermind_adapter import UniversalProposerAgent  # noqa: E402
from orchestrator import ImmutableManifest, SecurityWatchdog, DeterministicVerifier  # noqa: E402


def test_pilar_1_repo_callgraph() -> None:
    print("\n=== [PILAR 1] RepoCallGraph Multi-Arquivo (Python & C++) ===")
    with tempfile.TemporaryDirectory() as tmp:
        d = Path(tmp)
        (d / "math_utils.py").write_text(
            "TAX_RATE = 7\n\ndef compute_tax(x):\n    return x * TAX_RATE\n",
            encoding="utf-8",
        )
        (d / "main_app.py").write_text(
            "from math_utils import compute_tax, TAX_RATE\n\n"
            "def run_benchmark():\n"
            "    tot = 0\n"
            "    for i in range(1, 50000):\n"
            "        tot += i\n"
            "    return compute_tax(tot) + TAX_RATE\n",
            encoding="utf-8",
        )
        ctx = RepoCallGraph.extract_repo_context(str(d / "main_app.py"))
        assert len(ctx.dependencies) == 1
        assert "def compute_tax(x):" in ctx.context_summary
        assert "TAX_RATE = 7" in ctx.context_summary

        sl = extract_hot_slice(
            (d / "main_app.py").read_text(encoding="utf-8"),
            lang="python",
            extra_context=ctx.context_summary,
        )
        assert "compute_tax" in sl.context_hint

        # C++ multi-arquivo
        (d / "helpers.hpp").write_text(
            "#pragma once\nstatic inline int scale_val(int v) { return v * 2; }\n",
            encoding="utf-8",
        )
        (d / "main.cpp").write_text(
            '#include <iostream>\n#include "helpers.hpp"\nint main(){ std::cout << scale_val(5); return 0; }\n',
            encoding="utf-8",
        )
        ctx_cpp = RepoCallGraph.extract_repo_context(str(d / "main.cpp"))
        assert len(ctx_cpp.dependencies) == 1 and "scale_val" in ctx_cpp.context_summary
    print("  [PASS] RepoCallGraph resolveu dependências Python (compute_tax/TAX_RATE) e C++ (helpers.hpp)")


def test_pilar_2_formal_z3_and_fuzzer() -> None:
    print("\n=== [PILAR 2] FormalVerifier (Z3 SMT + Lógica + PropertyFuzzer) ===")
    assert HAS_Z3, "z3 deve estar disponível neste ambiente"

    # 1. Prova formal de equivalência algébrica
    r_ok = Z3EquivalenceProver.prove_symbolic_equality("(n - 1) * n // 2", "(n * n - n) // 2")
    assert r_ok.status == "PROVED", r_ok.detail

    # 2. Contra-exemplo formal de off-by-one (Gauss range(1, N) vs N*(N+1)//2)
    base_sum = "def run_benchmark():\n    s = 0\n    for i in range(1, 50000):\n        s += i\n    return s\n"
    bad_off1 = "def run_benchmark():\n    return 50000 * 50001 // 2\n"
    good_exact = "def run_benchmark():\n    return 49999 * 50000 // 2\n"

    r_bad = Z3EquivalenceProver.check_closed_form_python(base_sum, bad_off1)
    assert r_bad.status == "COUNTEREXAMPLE" and r_bad.counterexample is not None, r_bad.detail

    r_good = Z3EquivalenceProver.check_closed_form_python(base_sum, good_exact)
    assert r_good.status == "PROVED", r_good.detail

    # 3. Raciocínio lógico geral via Z3 (sistema de equações inteiras)
    r_logic = Z3EquivalenceProver.solve_logic_constraints(
        ["x + y == 20", "2 * x - y == 10", "x >= 0", "y >= 0"],
        ["x", "y"],
    )
    assert r_logic.status == "PROVED" and r_logic.counterexample == {"x": 10, "y": 10}, r_logic.detail

    # 4. PropertyFuzzer detecta bug de borda em função parametrizada
    fn_base = "def solve(arr):\n    return len(set(arr))\n"
    fn_bug = "def solve(arr):\n    if not arr: return 1\n    return len(set(arr))\n"
    fz_bad = PropertyFuzzer.fuzz_python_function(fn_base, fn_bug, func_name="solve")
    assert fz_bad.status == "COUNTEREXAMPLE", fz_bad.detail
    fz_ok = PropertyFuzzer.fuzz_python_function(fn_base, fn_base, func_name="solve")
    assert fz_ok.status == "PROVED", fz_ok.detail
    print(f"  [PASS] Z3: PROVED(exact), COUNTEREXAMPLE(off-by-one={r_bad.counterexample}), LogicSAT={r_logic.counterexample}; Fuzzer OK")


def test_pilar_3_mcts_depth_and_map_elites() -> None:
    print("\n=== [PILAR 3] SymbolicMCTS Multi-Profundidade + MAPElitesArchive + Z3->TextGrad ===")
    base = "def run_benchmark():\n    s = 0\n    for i in range(1, 50000):\n        s += i\n    return s\n"
    bad_off1 = "def run_benchmark():\n    return 50000 * 50001 // 2\n"
    good_exact = "def run_benchmark():\n    return (50000 - 1) * 50000 // 2\n"

    mcts = SymbolicMCTS(max_depth=3, num_islands=2)
    captured_grads = []

    def repair_fn(bad_code: str, grad: str) -> str:
        captured_grads.append(grad)
        return good_exact

    out = mcts.search_with_repair(
        base,
        [("OffByOne", bad_off1)],
        repair_fn=repair_fn,
        lang="python",
        max_repairs=2,
        max_depth=3,
        run_formal=True,
    )
    assert len(captured_grads) == 1 and "Contra-exemplo formal" in captured_grads[0]
    assert len(out) >= 1 and "(50000 - 1)" in out[0][1]
    stats = mcts.archive.summary_stats()
    assert stats["cells_filled"] >= 1
    print(f"  [PASS] Z3 bloqueou off-by-one, enviou contra-exemplo ao TextGrad e MCTS reparou (archive={stats})")


def test_pilar_4_5_semantics_and_hw_telemetry() -> None:
    print("\n=== [PILARES 4 & 5] SemanticFlowAnalyzer (DP/String) + HWTelemetry (RAM & Assembly) ===")
    dp_code = (
        "def ways(r, c):\n"
        "    if r == 0 or c == 0: return 1\n"
        "    return ways(r - 1, c) + ways(r, c - 1)\n"
        "def run_benchmark():\n    return ways(10, 10)\n"
    )
    prof_dp = SemanticFlowAnalyzer.analyze(dp_code, lang="python")
    assert "dp_overlapping_subproblems" in prof_dp.bottleneck_tags and prof_dp.complexity_hint == "O(2^N)"

    str_code = "def run_benchmark():\n    s = ''\n    for i in range(10000):\n        s += 'a'\n    return len(s)\n"
    prof_str = SemanticFlowAnalyzer.analyze(str_code, lang="python")
    assert "quadratic_string_concat" in prof_str.bottleneck_tags

    mem_base = "def run_benchmark():\n    xs = [i for i in range(50000)]\n    return sum(xs)\n"
    mem_opt = "def run_benchmark():\n    return 49999 * 50000 // 2\n"
    mem_cmp = HWTelemetry.compare_python_memory(mem_base, mem_opt)
    assert mem_cmp["ok"] and mem_cmp["ram_reduction_pct"] > 80.0, mem_cmp

    asm_sample = (
        "main:\n"
        "  vmovups (%rdi), %ymm0\n"
        "  vaddps %ymm1, %ymm0, %ymm0\n"
        "  movq %rax, -16(%rbp)\n"
        "  jne .Lloop\n"
        "  ret\n"
    )
    asm_m = HWTelemetry.analyze_assembly(asm_sample)
    assert asm_m.simd_insns == 2 and asm_m.branch_insns == 1 and asm_m.stack_spills == 1
    print(f"  [PASS] DP/String tags OK; RAM delta={mem_cmp['base_peak_kb']}KB -> {mem_cmp['cand_peak_kb']}KB (-{mem_cmp['ram_reduction_pct']}%); ASM={asm_m.summary()}")


def test_pilar_6_live_unseen() -> None:
    print("\n=== [PILAR 6] Bateria Live (:8088 Qwen3-0.6B) — DP 2D, String & Multi-Arquivo ===")
    m = ImmutableManifest("manifest.json")
    wd = SecurityWatchdog(m)
    v = DeterministicVerifier(m, wd)
    ua = UniversalProposerAgent(m, base_url="http://127.0.0.1:8088/v1")

    live_cases = [
        (
            "L01_dp_2d_grid",
            "def ways(r, c):\n"
            "    if r == 0 or c == 0:\n"
            "        return 1\n"
            "    return ways(r - 1, c) + ways(r, c - 1)\n\n"
            "def run_benchmark():\n"
            "    return ways(11, 11)\n",
        ),
        (
            "L02_string_concat",
            "def run_benchmark():\n"
            "    s = ''\n"
            "    for i in range(12000):\n"
            "        s += 'ab'\n"
            "    return len(s)\n",
        ),
    ]

    wins = 0
    for name, code in live_cases:
        cands = ua.propose_parallel_candidates(code, lang="python")
        best_ok, best_sp = False, 1.0
        for strat, cand in cands:
            ev = v.evaluate(code, cand)
            if ev.get("valid") and float(ev.get("score") or 0.0) >= 1.15:
                best_ok = True
                best_sp = max(best_sp, float(ev["score"]))
        print(f"  [{name}] cands={len(cands)} | ok={best_ok} | speedup={best_sp:.2f}x")
        if best_ok:
            wins += 1
    assert wins == len(live_cases), f"Esperado {len(live_cases)}/{len(live_cases)}, obteve {wins}"


def main() -> int:
    test_pilar_1_repo_callgraph()
    test_pilar_2_formal_z3_and_fuzzer()
    test_pilar_3_mcts_depth_and_map_elites()
    test_pilar_4_5_semantics_and_hw_telemetry()
    test_pilar_6_live_unseen()
    print("\n=== TODOS OS 6 PILARES VALIDADOS COM SUCESSO ===")
    return 0


if __name__ == "__main__":
    sys.exit(main())
