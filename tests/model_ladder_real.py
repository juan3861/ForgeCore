#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Escada REAL: o modelo de verdade, julgado pelo juiz de verdade.

Até aqui a escada (`tests/model_ladder.py`, `tests/c_model_ladder.py`) usa candidatos
escritos à mão que representam cada faixa de parâmetros. Isso prova o juiz, não o modelo.
Este script fecha a lacuna: ele chama o llama-server e mede o que o modelo entrega.

Modo `--dry`: usa um servidor falso local, sem modelo nenhum. Serve para provar que o
encanamento (HTTP, prompt, extração de código, juiz, tokens) funciona antes de gastar
uma única inferência. Em dry o resultado é lixo por construção — o stub devolve código
constante — e é isso que se espera ver.

Uso:
    python tests/model_ladder_real.py --dry              # encanamento, sem modelo
    python tests/model_ladder_real.py --url http://127.0.0.1:8080/v1/chat/completions
    python tests/model_ladder_real.py --lang c --url ... # caminho nativo

O que ele reporta por rodada: quantos candidatos o modelo propôs, o melhor veredito, o
ganho e os tokens gastos. A comparação com a escada simulada é o produto final.
"""

import argparse
import json
import os
import sys
import tempfile
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
os.chdir(ROOT)
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "tests"))

BASE_PY = '''def run_benchmark():
    n = 30000
    count = 0
    for x in range(2, n):
        is_prime = True
        for d in range(2, int(x ** 0.5) + 1):
            if x % d == 0:
                is_prime = False
                break
        if is_prime:
            count += 1
    return count
'''

BASE_C = '''#include <stdio.h>
#define N 30000
static int is_prime(int n) {
    if (n < 2) return 0;
    for (int i = 2; i * i <= n; i++)
        if (n % i == 0) return 0;
    return 1;
}
int main(void) {
    long count = 0;
    for (int x = 0; x < N; x++)
        if (is_prime(x)) count++;
    printf("%ld\\n", count);
    return 0;
}
'''


def manifest_with_url(url: str, timeout_s: float) -> str:
    with open(os.path.join(ROOT, "manifest.json"), "r", encoding="utf-8") as f:
        d = json.load(f)
    d["llm_endpoint"]["url"] = url
    d["llm_endpoint"]["timeout_s"] = timeout_s
    p = os.path.join(tempfile.mkdtemp(dir=os.path.join(ROOT, ".scratch")), "manifest_real.json")
    with open(p, "w", encoding="utf-8") as f:
        json.dump(d, f, indent=2, ensure_ascii=False)
    return p


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--url", default=None, help="endpoint /v1/chat/completions")
    ap.add_argument("--dry", action="store_true", help="usa stub local, sem modelo")
    ap.add_argument("--lang", default="python", choices=["python", "c"])
    ap.add_argument("--rounds", type=int, default=3)
    ap.add_argument("--timeout", type=float, default=120.0)
    a = ap.parse_args()

    stub = None
    url = a.url
    if a.dry:
        from stub_llm_faults import StubLLM
        stub = StubLLM(mode="ok")
        url = stub.url
        print(f"[dry] stub local em {url} — nenhum modelo será chamado")
    if not url:
        with open(os.path.join(ROOT, "manifest.json"), "r", encoding="utf-8") as f:
            url = json.load(f)["llm_endpoint"]["url"]
    print(f"[alvo] {url} | linguagem {a.lang} | {a.rounds} rodada(s)")

    from orchestrator import ForgeCoreOrchestrator

    mpath = manifest_with_url(url, a.timeout)
    eng = ForgeCoreOrchestrator(mpath)
    ws = os.path.join(ROOT, "workspace")
    os.makedirs(ws, exist_ok=True)
    target = os.path.join(ws, "real_ladder.c" if a.lang == "c" else "real_ladder.py")
    with open(target, "w", encoding="utf-8") as f:
        f.write(BASE_C if a.lang == "c" else BASE_PY)

    t0 = time.time()
    try:
        if a.lang == "c":
            rep = eng.optimize_native_module(target, lang="c", max_rounds=a.rounds)
        else:
            rep = eng.process_target(target, max_rounds=a.rounds)
    finally:
        if stub:
            stub.stop()

    tokens = getattr(eng.proposer, "tokens_used", 0)
    calls = getattr(eng.proposer, "calls", 0)
    print("\n--- resultado ---")
    print(f"  estágio    : {rep.get('stage')}")
    print(f"  ganho      : {rep.get('score')}")
    print(f"  skill      : {rep.get('skill')}")
    print(f"  env        : {rep.get('env_id')}")
    print(f"  chamadas   : {calls} | tokens de geração: {tokens}")
    print(f"  tempo      : {time.time() - t0:.1f}s")
    if a.dry:
        print("\n  [dry] o stub devolve código constante: reprovar aqui é o esperado.")
        print("  O que este modo prova é o encanamento, não a capacidade do modelo.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
