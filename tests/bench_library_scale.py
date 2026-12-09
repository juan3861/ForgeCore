#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Quanto custa a biblioteca quando ela cresce?

O Estágio 1 promete milissegundos, mas ele importa cada skill, roda `match()` em todos
e — na cadeia — paga um ciclo de juiz por candidato aprovado. Este benchmark separa
esses dois custos e diz se índice é necessário ou se é otimização preventiva.

Uso: python tests/bench_library_scale.py [--sizes 10,50,200,500]
"""

import os
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
os.chdir(ROOT)
sys.path.insert(0, str(ROOT))

from orchestrator import FastScannerAndSkillRunner, SecurityWatchdog, ImmutableManifest  # noqa: E402
from native_verifier import scratch_root  # noqa: E402

TARGET = """def run_benchmark():
    total = 0
    for i in range(1, 300001):
        if i % 2 == 0:
            total += i
    return total
"""

# Cada skill sintético é realista: um regex específico que NÃO casa com o alvo.
SKILL = '''import re

PATTERN = re.compile(r"pattern_{i}\\s*=\\s*\\d+")

def match(code: str) -> bool:
    return bool(PATTERN.search(code))

def apply(code: str) -> str:
    return PATTERN.sub("pattern_{i} = 0", code)
'''


def build_lib(n: int, base: str) -> str:
    for i in range(n):
        with open(os.path.join(base, f"skill_{i:05d}_x.py"), "w", encoding="utf-8") as f:
            f.write(SKILL.format(i=i))
    return base


class _NullIndex:
    """Índice desligado: força inspeção completa. É o controle do experimento."""

    def entry(self, path):
        return None

    def update(self, *a, **k):
        pass

    def save(self):
        pass


def main() -> int:
    sizes = [10, 50, 200, 500]
    if "--sizes" in sys.argv:
        sizes = [int(x) for x in sys.argv[sys.argv.index("--sizes") + 1].split(",")]

    wd = SecurityWatchdog(ImmutableManifest("manifest.json"))
    print(f"{'skills':>8} {'sem índice':>12} {'com índice':>12} {'ganho':>8} {'por skill':>10}")
    print("-" * 56)
    rows = []
    for n in sizes:
        base = tempfile.mkdtemp(dir=scratch_root(), prefix=f"lib{n}_")
        build_lib(n, base)

        # Aquecimento: paga o scan do antivírus nos arquivos recém-criados e grava o
        # índice. Sem esta etapa o benchmark mede o antivírus, não o código — medido:
        # 949ms na primeira varredura contra 19ms na segunda, mesmos 10 arquivos.
        FastScannerAndSkillRunner(skills_dir=base, watchdog=wd).scan_candidates(TARGET, lang="python")
        FastScannerAndSkillRunner(skills_dir=base, watchdog=wd).scan_candidates(TARGET, lang="python")

        # Controle: processo novo, caches de memória vazios, índice desligado.
        sc_off = FastScannerAndSkillRunner(skills_dir=base, watchdog=wd)
        sc_off.index = _NullIndex()
        t0 = time.perf_counter()
        assert len(sc_off.scan_candidates(TARGET, lang="python")) == 0
        off_ms = (time.perf_counter() - t0) * 1000

        # Com índice: mesmo cenário, índice em disco disponível.
        sc_on = FastScannerAndSkillRunner(skills_dir=base, watchdog=wd)
        t0 = time.perf_counter()
        assert len(sc_on.scan_candidates(TARGET, lang="python")) == 0
        on_ms = (time.perf_counter() - t0) * 1000

        rows.append((n, off_ms, on_ms))
        print(f"{n:>8} {off_ms:>10.2f}ms {on_ms:>10.2f}ms "
              f"{off_ms / max(on_ms, 0.001):>7.1f}x {on_ms / n * 1000:>8.1f}µs")

    if len(rows) >= 2:
        n1, off1, on1 = rows[-1]
        print(f"\n  com {n1} skills: processo novo custa {on1:.1f}ms "
              f"({on1 / n1 * 1000:.0f}µs por skill) em vez de {off1:.1f}ms")
    print("\n  Nota: isto mede só a VARREDURA. O custo da cadeia (um ciclo de juiz por\n"
          "  candidato aprovado) é medido no T48/T49 e é ordens de grandeza maior.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
