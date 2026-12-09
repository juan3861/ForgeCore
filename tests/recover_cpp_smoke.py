#!/usr/bin/env python3
"""Script de recuperação: quando o sandbox voltar, rodar isto para validar C++.

Passos:
1. Re-coleta amostra C++ (o filtro antigo era hardcoded para python3)
2. Probe da primeira tarefa (mostra status/expected/got/evaluator)
3. Smoke test (3 tarefas, espera OPT@1 em todas)
"""
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent

def run(cmd):
    print(f"\n>>> {' '.join(cmd)}")
    return subprocess.run(cmd, cwd=str(ROOT))

print("=== PASSO 1: re-coletar amostra C++ ===")
r1 = run([sys.executable, "benchmarks/effibenchx.py", "--collect", "3", "--lang", "cpp"])
if r1.returncode != 0:
    print("FALHOU na coleta")
    sys.exit(1)

print("\n=== PASSO 2: probe da primeira tarefa ===")
r2 = run([sys.executable, "benchmarks/effibenchx.py", "--run", "--lang", "cpp", "--probe"])
# Probe pode falhar (é diagnóstico) — não aborta

print("\n=== PASSO 3: smoke test ===")
r3 = run([sys.executable, "benchmarks/effibenchx.py", "--run", "--lang", "cpp",
          "--smoke", "--limit", "3"])
if r3.returncode == 0:
    print("\n=== SMOKE C++ PASSOU ===")
else:
    print("\n=== SMOKE C++ FALHOU — examinar diag acima ===")
    print("Se o bug era no filtro de coleta (python3 hardcoded), a re-coleta resolveu.")
    print("Se persistir, o probe mostra exatamente onde quebra: status, expected vs got.")
sys.exit(r3.returncode)
