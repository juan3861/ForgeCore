"""Sonda: a biblioteca compõe? B só casa com a SAÍDA de A.

Sem composição, `scan_candidates` aplica todo skill ao código ORIGINAL — B nunca dispara
e o candidato A+B não existe. Esta sonda mede o buraco antes de qualquer mudança.
"""
import importlib.util
import os
import sys
import tempfile
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
os.chdir(ROOT)
sys.path.insert(0, ROOT)

from orchestrator import FastScannerAndSkillRunner, SecurityWatchdog, ImmutableManifest
from native_verifier import scratch_root

A = '''import re
PAT = re.compile(r"total = 0\\n    for i in range\\(1, 300001\\):\\n        if i % 2 == 0:\\n            total \\+= i\\n    return total")
def match(code): return bool(PAT.search(code))
def apply(code): return PAT.sub("total = sum(range(2, 300001, 2))\\n    return total", code)
'''

B = '''import re
PAT = re.compile(r"total = sum\\(range\\(2, 300001, 2\\)\\)")
def match(code): return bool(PAT.search(code))
def apply(code): return PAT.sub("total = 150000 * 150001", code)
'''

SRC = ("def run_benchmark():\n"
       "    total = 0\n"
       "    for i in range(1, 300001):\n"
       "        if i % 2 == 0:\n"
       "            total += i\n"
       "    return total\n")


def main():
    d = tempfile.mkdtemp(dir=scratch_root(), prefix="compose_")
    with open(os.path.join(d, "skill_1000_a.py"), "w", encoding="utf-8") as f:
        f.write(A)
    time.sleep(0.02)
    with open(os.path.join(d, "skill_2000_b.py"), "w", encoding="utf-8") as f:
        f.write(B)

    wd = SecurityWatchdog(ImmutableManifest("manifest.json"))
    sc = FastScannerAndSkillRunner(skills_dir=d, watchdog=wd)
    cands = sc.scan_candidates(SRC, lang="python")

    print("candidatos hoje :", [n for n, _ in cands])
    print("B sozinho?      :", any(n.startswith("skill_2000") for n, _ in cands))
    print("A+B composto?   :", any("+" in n for n, _ in cands))

    saida_a = cands[0][1] if cands else ""
    spec = importlib.util.spec_from_file_location("b", os.path.join(d, "skill_2000_b.py"))
    mb = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mb)
    print("B casaria com a saída de A?", mb.match(saida_a) if saida_a else "n/a")
    if saida_a:
        print("  saída de A:", saida_a.strip().splitlines()[1][:50])


if __name__ == "__main__":
    main()
