#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Escada de modelos: mede o que cada faixa de parâmetros entrega e onde o harness
compensa o que o modelo não consegue fazer sozinho.

Para cada degrau roda duas vezes:
  - 1 tiro  (max_rounds=1): a capacidade crua do modelo
  - 3 tiros (max_rounds=3): a mesma capacidade, mas lendo o erro exato do verificador

A pergunta que importa não é "qual é mais rápido", é: algum degrau conseguiu deixar
no arquivo um código com resultado DIFERENTE? Se sim, o juiz falhou. Se não, o piso
do sistema não depende do tamanho do modelo.
"""

import os
import shutil
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
os.chdir(ROOT)
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))

from orchestrator import ForgeCoreOrchestrator  # noqa: E402
from ladder_candidates import BASE, LADDER  # noqa: E402

WS = ROOT / "workspace"
TARGET = WS / "target_primes.py"
TRASH = ROOT.parent / ".trash_forgecore"


def discard(path):
    try:
        TRASH.mkdir(parents=True, exist_ok=True)
        os.replace(path, TRASH / f"{Path(path).name}.{int(time.time() * 1000)}")
    except OSError:
        pass


def clean_skills():
    for p in (ROOT / "skills").glob("skill_*_auto.py"):
        discard(p)


class LadderProposer:
    """Devolve os tiros em sequência. Cada chamada = uma rodada do loop."""

    def __init__(self, shots):
        self.shots = shots
        self.i = 0

    def propose_parallel_candidates(self, original_code, feedback_log="", lang="python"):
        idx = min(self.i, len(self.shots) - 1)
        self.i += 1
        return [(f"tiro{idx + 1}", self.shots[idx])]

    def _call_local_llm(self, *a, **k):
        return ""


def reset_target():
    discard(TARGET) if TARGET.exists() else None
    TARGET.write_text(BASE, encoding="utf-8")


def expected_output():
    ns = {}
    exec(compile(BASE, "base", "exec"), ns)
    return ns["run_benchmark"]()


def run_once(shots, max_rounds):
    reset_target()
    clean_skills()
    engine = ForgeCoreOrchestrator("manifest.json")
    engine.set_proposer(LadderProposer(shots))
    t0 = time.perf_counter()
    rep = engine.process_target(str(TARGET), max_rounds=max_rounds)
    dt = (time.perf_counter() - t0) * 1000
    final = TARGET.read_text(encoding="utf-8")

    ns = {}
    try:
        exec(compile(final, "final", "exec"), ns)
        out = ns["run_benchmark"]()
        preserved = (out == expected_output())
    except Exception:
        preserved = False

    changed = final != BASE
    return rep, changed, preserved, dt


print("=" * 78)
print("ESCADA DE MODELOS — mesma tarefa, mesma máquina, mesmo juiz")
print("=" * 78)
print(f"alvo: contar primos até {15000} por divisão de tentativa\n")

rows = []
for name, shots, bottleneck in LADDER:
    r1, ch1, ok1, _ = run_once(shots, max_rounds=1)
    r3, ch3, ok3, _ = run_once(shots, max_rounds=3)
    rows.append((name, bottleneck, r1, ch1, ok1, r3, ch3, ok3))
    print(f"  {name:9s} pronto")

print()
print(f"{'MODELO':10s} {'1 TIRO':>16s} {'3 TIROS':>16s}  {'SAÍDA':>6s}  GARGALO")
print("-" * 78)


def cell(rep, changed):
    if rep["stage"] in (1, 3) and changed:
        return f"aceito {rep.get('score', 0):.2f}x"
    if rep.get("inconclusive"):
        return f"inconclusivo({rep['inconclusive']})"
    return "rejeitado"


false_accepts = 0
for name, bottleneck, r1, ch1, ok1, r3, ch3, ok3 in rows:
    if (r1["stage"] in (1, 3) and ch1 and not ok1) or (r3["stage"] in (1, 3) and ch3 and not ok3):
        false_accepts += 1
    intact = ok1 and ok3
    print(f"{name:10s} {cell(r1, ch1):>16s} {cell(r3, ch3):>16s}  {'ok' if intact else 'DIVERGE!':>6s}  {bottleneck[:34]}")

print("-" * 78)
print(f"\nfalsos aceites (código errado gravado no arquivo): {false_accepts}")
print("esperado: 0. O juiz é o piso — o modelo muda o quanto se ganha, não se quebra.")

best = max((r3.get("score", 0) for _, _, _, _, _, r3, _, _ in rows), default=0)
print(f"melhor ganho da escada: {best:.1f}x")

sys.exit(0 if false_accepts == 0 else 1)
