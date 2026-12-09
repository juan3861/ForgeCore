"""Sonda: a composição vale a pena?

O caso que importa não é "A já ganha e A+B ganha mais" — aí o Estágio 1 para no A e a
composição é decoração. O caso que importa é: **A sozinho não passa no limiar, e A+B
passa**. Aqui A faz uma transformação neutra (inline de função), B só casa com a forma
que A produz e fecha em fórmula fechada.
"""
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
os.chdir(ROOT)
sys.path.insert(0, ROOT)

from orchestrator import ForgeCoreOrchestrator  # noqa: E402
from native_verifier import scratch_root  # noqa: E402

SRC = '''def eh_par(i):
    return i % 2 == 0


def run_benchmark():
    total = 0
    for i in range(1, 300001):
        if eh_par(i):
            total += i
    return total
'''

# A: inline da função. Neutro — não muda a ordem de grandeza.
A = '''import re

PAT = re.compile(r"if eh_par\\(i\\):")


def match(code: str) -> bool:
    return bool(PAT.search(code))


def apply(code: str) -> str:
    return PAT.sub("if i % 2 == 0:", code)
'''

# B: só casa com a forma JÁ INLINADA que A produz.
B = '''import re

PAT = re.compile(r"total = 0\\n    for i in range\\(1, 300001\\):\\n        if i % 2 == 0:\\n            total \\+= i\\n    return total")


def match(code: str) -> bool:
    return bool(PAT.search(code))


def apply(code: str) -> str:
    return PAT.sub("total = sum(range(2, 300001, 2))\\n    return total", code)
'''


def main():
    import time
    from orchestrator import FastScannerAndSkillRunner, SecurityWatchdog, ImmutableManifest

    d = os.path.join(scratch_root(), "compose2")
    os.makedirs(d, exist_ok=True)
    for f in os.listdir(d):
        try:
            os.remove(os.path.join(d, f))
        except OSError:
            pass
    with open(os.path.join(d, "skill_1000_a.py"), "w", encoding="utf-8") as f:
        f.write(A)
    time.sleep(0.02)
    with open(os.path.join(d, "skill_2000_b.py"), "w", encoding="utf-8") as f:
        f.write(B)

    wd = SecurityWatchdog(ImmutableManifest("manifest.json"))
    sc = FastScannerAndSkillRunner(skills_dir=d, watchdog=wd)
    cands = sc.scan_candidates(SRC, lang="python")
    print("candidatos:", [n for n, _ in cands])

    eng = ForgeCoreOrchestrator("tests/tmp_manifest_clang.json")
    for nome, code in cands:
        r = eng.verifier.evaluate(SRC, code)
        print(f"  {nome:<34} valid={r['valid']} score={r.get('score')}")


if __name__ == "__main__":
    main()
