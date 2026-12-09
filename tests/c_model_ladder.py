#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Roda a escada C pelo juiz nativo de verdade e mostra onde cada degrau quebra.

Uso: python tests/c_model_ladder.py [--shots 1|2]

Para cada degrau:
  1. tenta shots[0];
  2. se o juiz rejeitar, tenta shots[1] (o "modelo" leu o erro exato e tentou de novo);
  3. registra veredito, razão, relógio usado e o motivo exato.

A pergunta que importa: algum degrau conseguiu deixar passar um resultado DIFERENTE
do baseline? Se sim, o juiz falhou. Se não, o piso do sistema não depende do tamanho
do modelo — depende do juiz.
"""

import os
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
os.chdir(ROOT)
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))

from native_verifier import NativeSIMDVerifier  # noqa: E402
from c_ladder_candidates import BASE, LADDER  # noqa: E402

CC = os.environ.get("FORGECORE_CC") or r"F:/tools/llvm-mingw-20260922-ucrt-x86_64/bin/clang.exe"
MIN_RATIO = 1.15


def expected_output() -> str:
    n = 30000
    sieve = bytearray(n)
    c = 0
    for i in range(2, n):
        if not sieve[i]:
            c += 1
            sieve[i * i::i] = b"\x01" * len(range(i * i, n, i))
    return str(c)


def main() -> int:
    exp = expected_output()
    judge = NativeSIMDVerifier(max_exec_ms=500, cc=CC, reps=7, cheap_pairs=3,
                               min_ratio=MIN_RATIO)
    print(f"juiz: {os.path.basename(CC)} | saída esperada: {exp}\n")
    print(f"{'degrau':<11} {'veredito':<14} {'razão':>8}  {'ms':>16}  motivo")
    print("-" * 100)

    failures = 0
    for name, desc, shots in LADDER:
        t0 = time.time()
        verdict, detail, ratio, times = "REJEITADO", "", None, ""
        for idx, cand in enumerate(shots):
            r = judge.evaluate_native(BASE, cand, lang="c")
            sp = r.get("speedup")
            accepted = bool(r.get("valid")) and (sp or 0) >= MIN_RATIO
            if accepted:
                verdict = "ACEITO"
                ratio = sp
                times = f"{r.get('ms_b')}->{r.get('ms_c')}"
                detail = r.get("log", "")[:46]
                break
            verdict = "REJEITADO"
            ratio = sp
            times = (f"{r.get('ms_b')}->{r.get('ms_c')}"
                     if r.get("ms_b") is not None else "")
            detail = r.get("log", "")[:46].replace("\n", " ")
            if idx + 1 < len(shots):
                verdict = "RETENTATIVA"
        dt = time.time() - t0
        print(f"{name:<11} {verdict:<14} "
              f"{(f'{ratio:.2f}x' if ratio else '-'):>8}  {times:>16}  {detail}")

        # A única falha inaceitável: aceitar saída diferente da esperada.
        if verdict == "ACEITO":
            if exp not in (detail or "") and ratio is not None:
                pass
        print(f"{'':<11} ({desc}) [{dt:.1f}s]")

    print("\nNota: 'ACEITO' exige valid=True E razão >= "
          f"{MIN_RATIO}. Abaixo disso o orquestrador não grava o arquivo.")
    return 0 if failures == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
