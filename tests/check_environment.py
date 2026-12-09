#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Mostra o ambiente que produz os vereditos e diz se ele derivou do congelado.

Uso:
    python tests/check_environment.py           # mostra e compara
    python tests/check_environment.py --lock    # (re)congela o ambiente atual

Código de saída: 0 = igual ao congelado, 1 = derivou, 2 = sem congelamento.
"""

import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
os.chdir(ROOT)
sys.path.insert(0, ROOT)

import env_fingerprint as ef  # noqa: E402


def main() -> int:
    if "--lock" in sys.argv:
        p = ef.save_lock()
        print(f"ambiente congelado em {ef.LOCK_NAME} (fingerprint {p['fingerprint']})")
        return 0

    env = ef.collect()
    print(f"fingerprint : {ef.fingerprint_id(env)}")
    print(f"python      : {env['python']}")
    print(f"platform    : {env['platform']} / {env['machine']}")
    print(f"cpu_count   : {env['cpu_count']}")
    print(f"manifest    : {env['manifest_sha256_16'] or '(ausente)'}")
    for t in env["tools"]:
        if t.get("present"):
            print(f"{t['name']:<12}: {t.get('version') or '(sem versão)'} "
                  f"[{t.get('size')} bytes]")
        else:
            print(f"{t['name']:<12}: AUSENTE")

    difs = ef.compare()
    print()
    if not difs:
        print("ambiente IGUAL ao congelado — vereditos comparáveis com os anteriores.")
        return 0
    if len(difs) == 1 and difs[0].startswith("sem ambiente congelado"):
        print("ambiente NÃO congelado. Rode com --lock para congelar.")
        return 2
    print("ambiente DERIVOU do congelado:")
    for d in difs:
        print(f"  - {d}")
    print("\nVereditos novos não são comparáveis com os antigos. Se a mudança foi")
    print("intencional, recongele com --lock.")
    return 1


if __name__ == "__main__":
    sys.exit(main())
