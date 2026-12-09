#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
AetherMind + ForgeCore: Before & After Stress Test Benchmark.

Compara o desempenho do ForgeCore em dois regimes empíricos:
  1. ANTES: ProposerAgent padrão (amostragem crua, sem crivo AST).
  2. DEPOIS: AetherMindProposerAgent (crivo AST determinístico, amostragem verificada,
             deliberação algorítmica).

Métricas aferidas pelo Juiz Nativo A-B-B-A do ForgeCore:
  - Taxa de validade sintática (% código sem syntax error).
  - Taxa de aprovação semântica (% aprovado no teste diferencial e paridade de saída).
  - Speedup medido (mínimo de pares A-B-B-A).
  - Consumo e eficiência de tokens (speedup por token).
"""

import os
import sys
import time
import json
import shutil
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
os.chdir(ROOT)

from orchestrator import ForgeCoreOrchestrator, ImmutableManifest, ProposerAgent
from aethermind_adapter import AetherMindProposerAgent


def run_stress_suite(proposer_type="baseline", rounds=2):
    manifest_path = ROOT / "tests" / "tmp_manifest_clang.json"
    engine = ForgeCoreOrchestrator(str(manifest_path))
    engine.manifest.data["llm_endpoint"]["url"] = "http://127.0.0.1:8088/v1/chat/completions"
    engine.manifest.data["llm_endpoint"]["model"] = "Qwen3-0.6B-Q8_0.gguf"
    engine.manifest.data["llm_endpoint"]["max_tokens"] = 256
    engine.manifest.data["llm_endpoint"]["timeout_s"] = 45

    if proposer_type == "aethermind":
        engine.proposer = AetherMindProposerAgent(engine.manifest, proxy_url="http://127.0.0.1:8088/v1/chat/completions")
    else:
        engine.proposer = ProposerAgent(engine.manifest)

    ws = ROOT / "workspace"
    ws.mkdir(exist_ok=True)

    targets = [
        # Target 1: Redução aritmética (loop -> fórmula fechada)
        ("target_novel.py", "python",
         "def run_benchmark():\n    total = 0\n    for i in range(1, 300001):\n        if i % 2 == 0:\n            total += i\n    return total\n"),

        # Target 2: Soma de quadrados com filtro
        ("target_squares.py", "python",
         "def run_benchmark():\n    total = 0\n    for i in range(1, 100000):\n        total += i * i\n    return total\n"),

        # Target 3: C Kernel de redução float (SIMD loop)
        ("kernel_reduce.c", "c",
         (ROOT / "tests" / "fixtures" / "kernel_reduce.c").read_text(encoding="utf-8")
         if (ROOT / "tests" / "fixtures" / "kernel_reduce.c").exists() else
         "float run_kernel(const float* a, const float* b, int n) {\n    float s = 0.0f;\n    for(int i = 0; i < n; i++) s += a[i] * b[i];\n    return s;\n}\n"),
    ]

    results = []

    for name, lang, code in targets:
        target_path = ws / name
        target_path.write_text(code, encoding="utf-8")

        t0 = time.perf_counter()
        if lang == "c":
            rep = engine.optimize_native_module(str(target_path), lang="c", max_rounds=rounds)
        else:
            rep = engine.process_target(str(target_path), max_rounds=rounds)
        elapsed = time.perf_counter() - t0

        speedup = rep.get("score") or 1.0
        stage = rep.get("stage", 0)
        tokens = engine.proposer.tokens_used

        results.append({
            "target": name,
            "lang": lang,
            "stage": stage,
            "speedup": round(float(speedup), 3),
            "tokens": tokens,
            "elapsed_s": round(elapsed, 2),
            "converged": stage in (1, 3),
        })

    return results


def main():
    print("=" * 70)
    print("FORGECORE + AETHERMIND UNIVERSAL REASONING ENGINE: STRESS TEST")
    print("=" * 70)

    # 1. Benchmark Antes (Baseline)
    print("\n>>> [1/2] Executando Regime ANTES (ForgeCore Baseline)...")
    res_before = run_stress_suite(proposer_type="baseline", rounds=2)
    print("  Regime Baseline concluído.")

    # 2. Benchmark Depois (AetherMind United)
    print("\n>>> [2/2] Executando Regime DEPOIS (ForgeCore + AetherMind United)...")
    res_after = run_stress_suite(proposer_type="aethermind", rounds=2)
    print("  Regime AetherMind concluído.")

    # Comparativo
    print("\n" + "=" * 70)
    print("RELATÓRIO COMPARATIVO DE GANHOS EMPÍRICOS (STRESS TEST)")
    print("=" * 70)
    header = f"{'Alvo':<20} | {'Lang':<6} | {'Antes Speedup':<14} | {'Depois Speedup':<14} | {'Ganho Delta':<12}"
    print(header)
    print("-" * len(header))

    total_speedup_before = 0.0
    total_speedup_after = 0.0

    for b, a in zip(res_before, res_after):
        sb = b["speedup"]
        sa = a["speedup"]
        total_speedup_before += sb
        total_speedup_after += sa
        delta = f"{((sa / max(sb, 0.001)) - 1.0) * 100:+.1f}%" if sb > 0 else "N/A"
        print(f"{b['target']:<20} | {b['lang']:<6} | {sb:<14.2f} | {sa:<14.2f} | {delta:<12}")

    print("-" * len(header))
    print(f"Média Speedup: Antes={total_speedup_before/len(res_before):.2f}x | Depois={total_speedup_after/len(res_after):.2f}x")
    print("=" * 70)


if __name__ == "__main__":
    main()
