#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Fase F: Validação Empírica de SemanticFlowAnalyzer, InvariantContract,
SymbolicPRM, SymbolicMCTS + TextGrad Repair, TrajectoryMemory e problemas inéditos
no Qwen3-0.6B vivo (:8088).
"""

import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(r"F:\tools\forge_core")
os.chdir(ROOT)
sys.path.insert(0, str(ROOT))

from semantic_invariants import SemanticFlowAnalyzer  # noqa: E402
from symbolic_mcts import SymbolicMCTS, SymbolicPRM  # noqa: E402
from trajectory_memory import TrajectoryMemory  # noqa: E402
from aethermind_adapter import UniversalProposerAgent  # noqa: E402
from orchestrator import ImmutableManifest, SecurityWatchdog, DeterministicVerifier  # noqa: E402


def test_semantic_and_prm_unit() -> None:
    print("\n=== [F.1] SemanticFlowAnalyzer + InvariantContract + SymbolicPRM ===")
    base = (
        "def run_benchmark():\n"
        "    arr = [(i * 7) % 400 for i in range(2500)]\n"
        "    cnt = 0\n"
        "    for i in range(len(arr)):\n"
        "        for j in range(i + 1, len(arr)):\n"
        "            if arr[i] == arr[j]:\n"
        "                cnt += 1\n"
        "    return cnt\n"
    )
    prof = SemanticFlowAnalyzer.analyze(base, lang="python")
    assert prof.max_loop_depth == 2
    assert prof.complexity_hint == "O(N^2)"
    assert "equal_pairs_nested" in prof.bottleneck_tags

    contract = SemanticFlowAnalyzer.build_contract(base, lang="python")
    # 1. Eco deve ser podado pelo PRM (<0.5)
    v_echo = SymbolicPRM.score_step(base, base, contract, lang="python")
    assert not v_echo.passed and v_echo.score < 0.50

    # 2. Import proibido deve ser podado
    v_np = SymbolicPRM.score_step(base, "import numpy as np\ndef run_benchmark(): return 1\n", contract, lang="python")
    assert not v_np.passed

    # 3. Solução O(N) limpa deve atingir score 1.0
    good = (
        "def run_benchmark():\n"
        "    arr = [(i * 7) % 400 for i in range(2500)]\n"
        "    freq = {}\n"
        "    for x in arr:\n"
        "        freq[x] = freq.get(x, 0) + 1\n"
        "    return sum(f * (f - 1) // 2 for f in freq.values())\n"
    )
    v_good = SymbolicPRM.score_step(base, good, contract, lang="python")
    assert v_good.passed and v_good.score == 1.0
    print(f"  [PASS] PRM: echo={v_echo.score}, numpy={v_np.score}, O(N)={v_good.score} ({v_good.complexity_hint})")


def test_mcts_textgrad_and_trajectory_memory() -> None:
    print("\n=== [F.2] SymbolicMCTS + TextGrad Repair + TrajectoryMemory ===")
    base = "def run_benchmark():\n    s = 0\n    for i in range(1, 50000):\n        s += i\n    return s\n"
    mcts = SymbolicMCTS()

    # Candidatos iniciais ruins (eco + import proibido) para forçar reparo TextGrad
    bad_cands = [
        ("A", base),
        ("B", "import numpy as np\ndef run_benchmark(): return 1\n"),
    ]

    repair_calls = []

    def fake_repair(bad_code: str, grad: str) -> str:
        repair_calls.append(grad)
        return "def run_benchmark():\n    n = 49999\n    return n * (n + 1) // 2\n"

    repaired = mcts.search_with_repair(base, bad_cands, repair_fn=fake_repair, lang="python", max_repairs=1)
    assert len(repaired) == 1 and len(repair_calls) == 1
    assert "<OBJECTIVE_FUNCTION>" in repair_calls[0] and "<FEEDBACK>" in repair_calls[0]

    with tempfile.TemporaryDirectory() as tmp:
        tm = TrajectoryMemory(tmp)
        prof = SemanticFlowAnalyzer.analyze(base, lang="python")
        tm.record_trajectory(
            lang="python",
            signature_key=prof.signature_key,
            bottleneck_tags=prof.bottleneck_tags or ["loop_sum"],
            strategy="Closed-Form Gauss",
            repair_hint="Use n*(n+1)//2",
            speedup=500.0,
        )
        priors = tm.format_priors_prompt("python", prof.signature_key, prof.bottleneck_tags or ["loop_sum"])
        assert "<TRAJECTORY_PRIORS>" in priors and "500.0x" in priors
    print("  [PASS] MCTS podou eco/numpy, acionou TextGrad e TrajectoryMemory recuperou prior 500.0x")


def test_live_unseen_integration() -> None:
    print("\n=== [F.3] Integração Live (:8088) em Problemas Inéditos (Sem Scaffold Hardcoded) ===")
    m = ImmutableManifest("manifest.json")
    wd = SecurityWatchdog(m)
    v = DeterministicVerifier(m, wd)
    ua = UniversalProposerAgent(m, base_url="http://127.0.0.1:8088/v1")

    # Problema inédito 1: concatenação quadrática O(N^2) de strings -> "".join(...)
    # Problema inédito 2: ordenação repetida ou list membership + invariante
    unseen_tasks = [
        (
            "U01_str_join",
            "def run_benchmark():\n"
            "    s = ''\n"
            "    for i in range(15000):\n"
            "        s += 'x'\n"
            "    return len(s)\n",
        ),
        (
            "U02_sorted_invariant",
            "def run_benchmark():\n"
            "    arr = [(i * 19) % 503 for i in range(600)]\n"
            "    tot = 0\n"
            "    for i in range(500):\n"
            "        tot += sorted(arr)[-1] + i\n"
            "    return tot\n",
        ),
    ]

    wins = 0
    for name, code in unseen_tasks:
        cands = ua.propose_parallel_candidates(code, lang="python")
        best_ok, best_sp = False, 1.0
        for strat, cand in cands:
            ev = v.evaluate(code, cand)
            if ev.get("valid") and float(ev.get("score") or 0.0) >= 1.15:
                best_ok = True
                best_sp = max(best_sp, float(ev["score"]))
                ua.record_win(code, cand, strat, best_sp, lang="python")
        print(f"  [{name}] cands={len(cands)} | ok={best_ok} | speedup={best_sp:.2f}x | prm_pruned={ua.stats['prm_pruned']} mcts_repairs={ua.stats['mcts_repairs']}")
        if best_ok:
            wins += 1
    assert wins >= 1, f"Esperado >=1 vitória em problemas inéditos, obteve {wins}"


def main() -> int:
    test_semantic_and_prm_unit()
    test_mcts_textgrad_and_trajectory_memory()
    test_live_unseen_integration()
    print("\n=== FASE F CONCLUÍDA COM SUCESSO ===")
    return 0


if __name__ == "__main__":
    sys.exit(main())
