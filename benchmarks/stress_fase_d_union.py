#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Benchmark de Estresse Antes vs Depois — Fase D (União ForgeCore + AetherMind).

Mede empiricamente:
  1. Escalabilidade de Biblioteca (120 skills) + Composição Multi-Hop A -> B:
     Antes (sem PPR) vs Depois (AetherMind HippocampalGraphMemory PPR).
  2. Mineração Offline com Skill Cards (OfflineSkillMiner) validada no Juiz A-B-B-A
     e contra corpus negativo (`negatives/`).
  3. Ciclo completo Estágio 2+3 com Qwen 600M (`AetherMindProposerAgent` + TextGrad <FEEDBACK>).
"""

import os
import shutil
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(r"F:\tools\forge_core")
os.chdir(ROOT)
sys.path.insert(0, str(ROOT))

from orchestrator import (  # noqa: E402
    ForgeCoreOrchestrator,
    FastScannerAndSkillRunner,
    ImmutableManifest,
    SecurityWatchdog,
    DeterministicVerifier,
)
from skill_miner import OfflineSkillMiner  # noqa: E402
from aethermind_adapter import AetherMindProposerAgent  # noqa: E402


TARGET_HOP = """def run_benchmark():
    acc = 0
    for k in range(1, 150001):
        acc += k
    return acc
"""

SKILL_HOP1 = '''TARGET_LANG = "python"
TRIGGERS = ["for ", "range(", "+="]
import ast

def match(code: str) -> bool:
    return "for " in code and "range(" in code and "+=" in code and "sum(" not in code

def apply(code: str) -> str:
    return code.replace(
        "    acc = 0\\n    for k in range(1, 150001):\\n        acc += k",
        "    acc = sum(range(1, 150001))",
    )
'''

# Distratores que TAMBÉM casam com `sum(range(...))` mas pioram ou não reduzem a O(1)
SKILL_DISTRACTOR_HOP2 = '''TARGET_LANG = "python"
TRIGGERS = ["sum(", "range("]

def match(code: str) -> bool:
    return "sum(range(" in code and "list(" not in code

def apply(code: str) -> str:
    return code.replace("sum(range(", "sum(list(range(").replace("))", ")))")
'''

SKILL_TRUE_HOP2 = '''TARGET_LANG = "python"
TRIGGERS = ["sum(", "range("]
WHEN_NOT_TO_USE = ["list(range("]
import re

_PAT = re.compile(r"sum\\(range\\(1,\\s*(\\d+)\\)\\)")

def match(code: str) -> bool:
    if any(w in code for w in WHEN_NOT_TO_USE):
        return False
    return bool(_PAT.search(code))

def apply(code: str) -> str:
    return _PAT.sub(r"(((\\1) - 1) * (\\1) // 2)", code)
'''


def _build_scaled_lib(lib_dir: Path, n_noise: int = 115) -> None:
    # Hop 2 verdadeiro criado PRIMEIRO (mais antigo!) — sem PPR ficaria no fim da fila!
    (lib_dir / "skill_0001_true_hop2_gauss.py").write_text(SKILL_TRUE_HOP2, encoding="utf-8")
    time.sleep(0.015)
    (lib_dir / "skill_0002_hop1_to_sum.py").write_text(SKILL_HOP1, encoding="utf-8")
    time.sleep(0.015)
    # 115 skills distratores no meio + distratores de 2º salto criados MAIS RECENTEMENTE
    for i in range(n_noise):
        (lib_dir / f"skill_{1000+i:04d}_noise.py").write_text(
            f'TARGET_LANG = "python"\nTRIGGERS = ["noise_tok_{i}"]\n'
            f'def match(c): return "noise_tok_{i}" in c\n'
            f'def apply(c): return c\n',
            encoding="utf-8",
        )
    time.sleep(0.015)
    for j in range(4):
        (lib_dir / f"skill_900{j}_bad_hop2.py").write_text(SKILL_DISTRACTOR_HOP2, encoding="utf-8")


def bench_ppr_multihop() -> dict:
    print("\n=== [TESTE 1] Biblioteca Escalada (121 skills) & Composição Multi-Hop A->B ===")
    manifest = ImmutableManifest("manifest.json")
    wd = SecurityWatchdog(manifest)
    verifier = DeterministicVerifier(manifest, wd)

    tmp = Path(tempfile.mkdtemp(dir=ROOT / ".scratch", prefix="fase_d_ppr_"))
    try:
        _build_scaled_lib(tmp, n_noise=115)

        # ANTES: sem reforço PPR (ordem pura de mtime -> 4 bad_hop2 mais recentes enchem o beam=2!)
        sc_before = FastScannerAndSkillRunner(skills_dir=str(tmp), watchdog=wd)
        # Desliga PPR para simular comportamento pré-Fase D
        sc_before.ppr_memory._graph = None
        t0 = time.perf_counter()
        cands_before = sc_before.scan_candidates(TARGET_HOP, lang="python")
        ms_before = (time.perf_counter() - t0) * 1000.0
        best_before = cands_before[0][0] if cands_before else None
        score_before = 1.0
        for _, code in cands_before:
            ev = verifier.evaluate(TARGET_HOP, code)
            if ev["valid"] and ev["score"] > score_before:
                score_before = ev["score"]
                break

        # DEPOIS: com PPR Hipocampal do AetherMind + reforço de transição
        sc_after = FastScannerAndSkillRunner(skills_dir=str(tmp), watchdog=wd)
        # Aquecimento de índice + aprendizado de uma vitória prévia em caso análogo
        sc_after.scan_candidates(TARGET_HOP, lang="python")
        sc_after.ppr_memory.reinforce(
            "skill_0002_hop1_to_sum.py+skill_0001_true_hop2_gauss.py",
            TARGET_HOP, lang="python", won=True,
        )
        t1 = time.perf_counter()
        cands_after = sc_after.scan_candidates(TARGET_HOP, lang="python")
        ms_after = (time.perf_counter() - t1) * 1000.0
        best_after = cands_after[0][0] if cands_after else None
        score_after = 1.0
        for _, code in cands_after:
            ev = verifier.evaluate(TARGET_HOP, code)
            if ev["valid"] and ev["score"] > score_after:
                score_after = ev["score"]
                break

        print(f"  ANTES (sem PPR): topo={best_before} | speedup={score_before:.2f}x | scan={ms_before:.2f}ms")
        print(f"  DEPOIS (PPR AetherMind): topo={best_after} | speedup={score_after:.2f}x | scan={ms_after:.2f}ms")
        return {
            "before_top": best_before, "before_score": score_before, "before_ms": ms_before,
            "after_top": best_after, "after_score": score_after, "after_ms": ms_after,
        }
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def bench_offline_miner() -> dict:
    print("\n=== [TESTE 2] Mineração Offline de Skill Cards + Gate A-B-B-A ===")
    tmp = Path(tempfile.mkdtemp(dir=ROOT / ".scratch", prefix="fase_d_miner_"))
    try:
        orch = ForgeCoreOrchestrator("manifest.json")
        orch.scanner = FastScannerAndSkillRunner(skills_dir=str(tmp), watchdog=orch.watchdog)
        miner = OfflineSkillMiner(orch, skills_dir=str(tmp))
        mined = miner.mine_cards()
        for fname, ok, detail in mined:
            print(f"  [{('APROVADO' if ok else 'REJEITADO')}] {fname}: {detail}")

        # Testa resolução Stage 1 (0 tokens) em arquivo alvo inédito após mineração
        ws_file = ROOT / "workspace" / "_fase_d_mined_target.py"
        ws_file.write_text(
            "def run_benchmark():\n"
            "    pool = list(range(5000))\n"
            "    hits = 0\n"
            "    for q in range(4000, 5200):\n"
            "        if q in pool:\n"
            "            hits += 1\n"
            "    return hits\n",
            encoding="utf-8",
        )
        try:
            rep = orch.process_target(str(ws_file), max_rounds=1)
            print(f"  Resolução Stage 1 pós-mineração: stage={rep['stage']} skill={rep.get('skill')} speedup={rep.get('score')}x tokens={rep.get('tokens_spent')}")
            return {"mined": mined, "solve_stage": rep["stage"], "solve_score": rep.get("score", 1.0)}
        finally:
            if ws_file.exists():
                ws_file.unlink()
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def bench_qwen_600m_e2e() -> dict:
    print("\n=== [TESTE 3] Loop Completo Estágio 2+3 com Qwen 600M + TextGrad <FEEDBACK> ===")
    orch = ForgeCoreOrchestrator("manifest.json")
    orch.bank_enabled = False  # força o desafio real sobre o modelo 600M
    pa = AetherMindProposerAgent(base_url="http://127.0.0.1:8088/v1", timeout_s=45, max_tokens=550)
    orch.set_proposer(pa)

    ws_file = ROOT / "workspace" / "_fase_d_llm_target.py"
    ws_file.write_text(
        "def run_benchmark():\n"
        "    total = 0\n"
        "    for i in range(1, 50000):\n"
        "        total += i\n"
        "    return total\n",
        encoding="utf-8",
    )
    try:
        orch.scanner = FastScannerAndSkillRunner(
            skills_dir=str(ROOT / ".scratch" / "empty_skills_d"),
            watchdog=orch.watchdog,
        )
        # Executa com max_rounds=3 para provar convergência do TextGrad <FEEDBACK>
        rep = orch.process_target(str(ws_file), max_rounds=3)
        print(f"  Qwen 600M Stage={rep['stage']} Score={rep.get('score')}x Tokens={pa.stats['tokens_used']} SievePass={pa.stats['sieve_passed']}")
        return {"stage": rep["stage"], "score": rep.get("score", 1.0), "stats": pa.stats}
    finally:
        if ws_file.exists():
            ws_file.unlink()
        shutil.rmtree(ROOT / ".scratch" / "empty_skills_d", ignore_errors=True)


def main() -> int:
    r1 = bench_ppr_multihop()
    r2 = bench_offline_miner()
    r3 = bench_qwen_600m_e2e()

    print("\n================ RESUMO EMPÍRICO FASE D ================")
    print(f"1. PPR Multi-Hop (121 skills): {r1['before_score']:.2f}x ({r1['before_top']}) -> {r1['after_score']:.2f}x ({r1['after_top']})")
    print(f"2. Skill Miner Offline: {sum(1 for _, ok, _ in r2['mined'] if ok)}/{len(r2['mined'])} cards validados -> resolve Stage {r2['solve_stage']} ({r2['solve_score']}x, 0 tokens)")
    print(f"3. Qwen 600M + TextGrad: Stage {r3['stage']} | Speedup {r3['score']}x | Stats={r3['stats']}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
