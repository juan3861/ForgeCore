"""Quantifica quanto do Opus-4.6-Reasoning-24k serve para o teto do ForgeCore.

O dataset é voltado para finetuning de raciocínio. O que o ForgeCore poderia usar:
traços de raciocínio sobre PERFORMANCE de código — material para os cartões de skill
(Fase C) e para few-shot do proponente. Medir a fração antes de apostar esforço.
"""
import json
import re
import sys
from collections import Counter
from pathlib import Path

ARQ = Path(__file__).resolve().parent.parent / ".scratch" / "opus46" / "opus.jsonl"

PERF = re.compile(
    r"\b(time complexit|O\(n|big.?o|benchmark|profil(e|ing)|latency|throughput|"
    r"memoiz|cache[- ]friendly|vectoriz|SIMD|AVX|premature optimi[sz]|"
    r"optimi[sz](e|ing) (the )?(loop|code|performance|algorithm|this)|"
    r"hot path|hot loop|constant factor|amortized|early exit|early return|"
    r"lookup table|precomput|binary search|sliding window|two.pointer)\b",
    re.IGNORECASE,
)
CODE = re.compile(r"```")

def iter_linhas():
    with open(ARQ, "r", encoding="utf-8", errors="replace") as f:
        for i, linha in enumerate(f):
            try:
                yield i, json.loads(linha)
            except ValueError:
                continue

def main() -> int:
    if not ARQ.exists():
        print(f"dataset não baixado: {ARQ}")
        return 2
    total = com_perf = com_codigo = com_ambos = 0
    fontes = Counter()
    exemplos = []
    for i, r in iter_linhas():
        total += 1
        fonte = r.get("source", "?")
        texto = []
        tem_codigo = False
        for m in r.get("messages") or []:
            for campo in ("reasoning_content", "content"):
                v = m.get(campo)
                if v:
                    texto.append(v)
                    if CODE.search(v):
                        tem_codigo = True
        blob = "\n".join(texto)
        perf = bool(PERF.search(blob))
        fontes[fonte] += 1
        if perf:
            com_perf += 1
        if tem_codigo:
            com_codigo += 1
        if perf and tem_codigo:
            com_ambos += 1
            if len(exemplos) < 5:
                exemplos.append({"linha": i, "fonte": fonte,
                                 "recorte": blob[:220].replace("\n", " ")})

    print(f"linhas totais          : {total}")
    print(f"com raciocínio de perf.: {com_perf} ({com_perf/total*100:.1f}%)")
    print(f"com bloco de código    : {com_codigo} ({com_codigo/total*100:.1f}%)")
    print(f"código + performance   : {com_ambos} ({com_ambos/total*100:.1f}%)")
    print("\npor fonte (top 5):")
    for f, n in fontes.most_common(5):
        print(f"  {n:>6}  {f[:70]}")
    print("\nrecortes de raciocínio sobre performance:")
    for e in exemplos:
        print(f"  [{e['linha']}] {e['recorte'][:150]}")
    return 0

if __name__ == "__main__":
    sys.exit(main())
