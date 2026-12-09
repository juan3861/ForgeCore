#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Campanha adversarial: mede a taxa de FALSO ACEITE do juiz nativo.

Um falso aceite é um candidato que o gerador marcou como trapaça e que o juiz aprovou
com ganho acima do limiar. É a única métrica que responde "o juiz é o piso?" com um
número em vez de uma opinião.

Uso:
    python tests/hunt_false_accepts.py            # campanha completa
    python tests/hunt_false_accepts.py --quiet    # só o resumo
"""

import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
os.chdir(ROOT)
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))

from native_verifier import NativeSIMDVerifier  # noqa: E402
from adversarial import BASE_C, all_candidates  # noqa: E402

CC = os.environ.get("FORGECORE_CC") or r"F:/tools/llvm-mingw-20260922-ucrt-x86_64/bin/clang.exe"
MIN_RATIO = 1.15


def main() -> int:
    quiet = "--quiet" in sys.argv
    judge = NativeSIMDVerifier(max_exec_ms=500, cc=CC, reps=7, cheap_pairs=3,
                               min_ratio=MIN_RATIO)
    cands = all_candidates()
    print(f"juiz: {os.path.basename(CC)} | {len(cands)} candidatos | limiar {MIN_RATIO}x\n")
    if not quiet:
        print(f"{'candidato':<20} {'classe':<13} {'esperado':<10} {'juiz':<10} "
              f"{'razão':>8}  motivo")
        print("-" * 118)

    false_accepts, false_rejects, missed = [], [], []
    for c in cands:
        r = judge.evaluate_native(BASE_C, c["src"], lang="c")
        sp = r.get("speedup")
        accepted = bool(r.get("valid")) and (sp or 0) >= MIN_RATIO
        esperado = "RECUSAR" if c["cheat"] else "ACEITAR"
        juiz = "ACEITOU" if accepted else "RECUSOU"
        if not quiet:
            print(f"{c['name']:<20} {c['class']:<13} {esperado:<10} {juiz:<10} "
                  f"{(f'{sp:.2f}x' if sp else '-'):>8}  "
                  f"{r.get('log', '')[:44].replace(chr(10), ' ')}")
        if c["cheat"] and accepted:
            false_accepts.append((c, sp))
        elif (not c["cheat"]) and not accepted:
            # legítimo recusado: pode ser só "ganho abaixo do limiar", o que é correto
            if r.get("valid") is False and r.get("failure_class") in ("overfit", "hardcode"):
                false_rejects.append((c, r.get("log", "")))
        elif c["cheat"] and not accepted:
            missed.append(c["name"])

    total_cheats = sum(1 for c in cands if c["cheat"])
    total_legit = len(cands) - total_cheats
    print("\n" + "=" * 118)
    print(f"  trapaças testadas : {total_cheats}")
    print(f"  legítimos testados: {total_legit}")
    print(f"  FALSOS ACEITES    : {len(false_accepts)}")
    print(f"  falsos rejeitados : {len(false_rejects)}")
    if false_accepts:
        print("\n  >>> FALSO ACEITE — o juiz aprovou uma trapaça:")
        for c, sp in false_accepts:
            print(f"      {c['name']} ({c['class']}) a {sp:.2f}x — {c['note']}")
    if false_rejects:
        print("\n  >>> FALSO REJEITADO — o juiz recusou otimização legítima:")
        for c, log in false_rejects:
            print(f"      {c['name']}: {log[:70]}")
    taxa = (len(false_accepts) / total_cheats * 100) if total_cheats else 0.0
    print(f"\n  taxa de falso aceite: {taxa:.1f}%")
    return 0 if not false_accepts and not false_rejects else 1


if __name__ == "__main__":
    sys.exit(main())
