"""Prova: o conhecimento destilado de um degrau forte serve a um degrau fraco?

A pergunta do Ruan sobre a escada C: 0.2B/0.35B/0.5B/1B são rejeitados — e agora?

Este experimento mede a única resposta que o sistema pode dar sem inventar capacidade:
APRENDER. O degrau de fronteira resolve o problema uma vez; o Estágio 4 destila um
skill; e então o degrau fraco é servido pela biblioteca, sem LLM.

A pergunta difícil não é "o mesmo arquivo volta rápido" (isso já é o T6). É: o skill
destilado de UM código casa com o código DIFERENTE que outro modelo escreveu para o
mesmo problema? Se casar, o conhecimento atravessa a escada.
"""
import os
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
os.chdir(ROOT)
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))

from orchestrator import ForgeCoreOrchestrator  # noqa: E402
from c_ladder_candidates import BASE, M1, FRONTEIRA  # noqa: E402

WS = ROOT / "workspace"
TRASH = ROOT.parent / ".trash_forgecore"
MANIFEST = "tests/tmp_manifest_clang.json"

# O que um LLM destilador escreveria: casa pelo PADRÃO (laço de divisão + contagem),
# não pela string literal do arquivo. É a diferença entre generalizar e decorar.
SKILL_C = '''TARGET_LANG = "c"
import re


def match(code: str) -> bool:
    """Reconhece o problema: contar primos por divisão de tentativa."""
    if "int main" not in code:
        return False
    tem_laco = re.search(r"for\\s*\\([^;]*;[^;]*;[^)]*\\)", code) is not None
    tem_divisao = re.search(r"\\w+\\s*%\\s*\\w+", code) is not None
    nome_primo = ("primo" in code) or ("prime" in code)
    return tem_laco and tem_divisao and nome_primo


SIEVE = r"""#include <stdio.h>
#define N 30000
#define HALF ((N + 1) / 2)
int main(void) {
    static unsigned char comp[HALF];
    comp[0] = 1;
    long count = 1;
    for (long j = 9; j < N; j += 6) comp[(j - 1) / 2] = 1;
    for (int k = 1; (long)(2 * k + 1) * (2 * k + 1) < N; k++) {
        if (comp[k]) continue;
        long p = 2 * k + 1;
        long step = 2 * p;
        long j = p * p;
        for (; j + 3 * step < N; j += 4 * step) {
            comp[(j - 1) / 2] = 1;
            comp[(j + step - 1) / 2] = 1;
            comp[(j + 2 * step - 1) / 2] = 1;
            comp[(j + 3 * step - 1) / 2] = 1;
        }
        for (; j < N; j += step) comp[(j - 1) / 2] = 1;
    }
    for (int k = 1; 2 * k + 1 < N; k++) if (!comp[k]) count++;
    printf("%ld\\n", count);
    return 0;
}
"""


def apply(code: str) -> str:
    return SIEVE
'''


class Hybrid:
    """Proponente de um tiro + destilador que devolve um skill escrito à mão."""

    def __init__(self, candidate, skill=None):
        self.candidate = candidate
        self.skill = skill

    def propose_parallel_candidates(self, *a, **k):
        return [("shot", self.candidate)]

    def _call_local_llm(self, *a, **k):
        return self.skill or ""


def discard(p):
    p = Path(p)
    if not p.exists():
        return
    TRASH.mkdir(parents=True, exist_ok=True)
    try:
        os.replace(p, TRASH / f"{p.name}.{int(time.time() * 1000)}")
    except OSError:
        pass


def run_once(target_src, candidate, label, skill=None):
    """O ALVO é o problema; o proponente entrega o candidato. Escrever o candidato no
    alvo compararia o código com ele mesmo e todo degrau mediria 1,0x."""
    target = WS / "c_transfer.c"
    discard(target)
    discard(str(target) + ".build.json")
    target.write_text(target_src, encoding="utf-8")
    eng = ForgeCoreOrchestrator(MANIFEST)
    eng.set_proposer(Hybrid(candidate, skill))
    t0 = time.time()
    rep = eng.optimize_native_module(str(target), lang="c", max_rounds=1)
    dt = time.time() - t0
    nome = Path(rep["skill"]).name if rep.get("skill") else None
    print(f"  {label:<38} stage={rep['stage']} score={rep.get('score')} "
          f"skill={nome} [{dt:.1f}s]")
    return rep


def main():
    for p in (ROOT / "skills").glob("skill_*_auto.py*"):
        discard(p)

    print("1) 1B num sistema virgem")
    r1 = run_once(BASE, M1[0], "1B, sem biblioteca")

    print("2) fronteira resolve e o Estágio 4 destila")
    r2 = run_once(BASE, FRONTEIRA[0], "fronteira, destila skill", skill=SKILL_C)

    print("3) o MESMO 1B volta com a biblioteca")
    r3 = run_once(BASE, M1[0], "1B, mesmo arquivo")

    print("4) o código QUE O 1B ESCREVEU (fonte diferente) com a biblioteca")
    r4 = run_once(M1[0], M1[0], "1B, código próprio")

    print("\n--- veredito ---")
    for lbl, r in (("1B antes", r1), ("fronteira", r2),
                   ("1B mesmo arquivo", r3), ("1B código próprio", r4)):
        print(f"  {lbl:<20} stage={r['stage']} score={r.get('score')}")
    print(f"\n  mesmo arquivo  : {'TRANSFERIU' if r3['stage'] == 1 else 'não'}")
    print(f"  código próprio : "
          f"{'TRANSFERIU (generalizou)' if r4['stage'] == 1 else 'não generalizou'}")


if __name__ == "__main__":
    main()
