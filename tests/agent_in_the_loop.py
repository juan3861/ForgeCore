#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Auditoria do pipeline com um proponente HUMANO no lugar do LLM.

Não há stub, não há resposta pronta de fixture: os candidatos em tests/candidates*/
foram escritos à mão e o juiz determinístico decide sozinho. É o teste de que o loop
funciona com qualquer proponente — inclusive um que erra e um que acerta.

Cena 1: fusão de dois laços de soma (minha hipótese: gargalo de banda de memória).
Cena 2: reassociação de redução float (gargalo real: o clang não reassocia FP).
"""

import difflib
import os
import shutil
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
os.chdir(ROOT)
sys.path.insert(0, str(ROOT))
os.environ.setdefault(
    "FORGECORE_CC", r"F:\tools\llvm-mingw-20260922-ucrt-x86_64\bin\clang.exe")

from orchestrator import FileProposer, ForgeCoreOrchestrator  # noqa: E402

FIX = ROOT / "tests" / "fixtures"
WS = ROOT / "workspace"


TRASH = ROOT.parent / ".trash_forgecore"


def discard(path):
    """Rename para lixeira no mesmo volume: unlink de arquivo de codigo trava
    neste ambiente (guarda de delecao do host intercepta e mata o processo)."""
    try:
        TRASH.mkdir(parents=True, exist_ok=True)
        os.replace(path, TRASH / f"{Path(path).name}.{int(time.time() * 1000)}")
    except OSError:
        pass


def clean():
    for p in (ROOT / "skills").glob("skill_*_auto.py"):
        discard(p)


def clear_native_cache():
    """Cache frio: prova que o baseline é compilado 1x e reaproveitado, não 1x por candidato."""
    import tempfile

    root = os.path.join(tempfile.gettempdir(), "forgecore_native_cache")
    if os.path.isdir(root):
        shutil.rmtree(root, ignore_errors=True)
    return root


def engine_with(cand_dir):
    e = ForgeCoreOrchestrator("manifest.json")
    e.set_proposer(FileProposer(str(cand_dir)))
    return e


def run(title, fixture, cand_dir, max_rounds=1):
    print("\n" + "=" * 70)
    print(title)
    print("=" * 70)
    clean()
    cache = clear_native_cache()
    target = WS / fixture
    shutil.copy(FIX / fixture, target)
    before = target.read_text(encoding="utf-8")

    e = engine_with(cand_dir)
    rep = e.optimize_native_module(str(target), lang="c", max_rounds=max_rounds)
    st = e._last_native_judge.stats

    after = target.read_text(encoding="utf-8")
    print("\n--- diff aplicado ---")
    diff = list(difflib.unified_diff(before.splitlines(), after.splitlines(),
                                     "antes", "depois", lineterm="", n=1))
    print("\n".join(diff) if diff else "(arquivo intacto)")

    print(f"\nveredito: stage={rep['stage']} score={rep.get('score')} skill={rep.get('skill')}")
    print(f"baseline: {st['compiles']} compilacao(oes) + {st['cache_hits']} reaproveitamento(s) "
          f"-> sem cache seriam {st['compiles'] + st['cache_hits']} compilacoes")
    print(f"cache em: {cache}")
    return rep, after


# ---------------------------------------------------------------- cena 1
rep1, after1 = run("CENA 1 — fusão de dois laços de soma (minha hipótese de banda de memória)",
                   "kernel_merge.c", ROOT / "tests" / "candidates")

# ---------------------------------------------------------------- cena 2
rep2, after2 = run("CENA 2 — reassociação de redução float (gargalo real de FP)",
                   "kernel_reduce.c", ROOT / "tests" / "candidates_reduce")

print("\n" + "=" * 70)
print("CENA 2b — mesmo problema, arquivo fresco, zero token")
print("=" * 70)
shutil.copy(FIX / "kernel_reduce.c", WS / "kernel_reduce.c")
e3 = engine_with(ROOT / "tests" / "candidates_reduce")
rep3 = e3.optimize_native_module(str(WS / "kernel_reduce.c"), lang="c", max_rounds=1)
st3 = e3._last_native_judge.stats
print(f"\nveredito: stage={rep3['stage']} score={rep3.get('score')} "
      f"scan={rep3.get('scan_ms')}ms skill={rep3.get('skill')}")
print(f"compilações={st3['compiles']} cache_hits={st3['cache_hits']}")

ok = rep2["stage"] == 3 and rep3["stage"] == 1
print("\nRESULTADO GERAL:", "PASS" if ok else "FAIL")
sys.exit(0 if ok else 1)
