"""Sonda: onde exatamente o smoke C++ quebra?

Contexto: o protocolo reporta 0/3 em C++ enquanto a verificação manual dos privados
passou 80/80. A rodada anterior tentou adivinhar o culpado; esta sonda elimina a
adivinhação, testando a cadeia em ordem e parando no primeiro elo que falha:

    1. o compilador existe e responde?
    2. o código humano compila? (rc + stderr)
    3. o binário roda e acerta UM teste privado?
    4. os 20 públicos (que alimentam o ranking) passam?
    5. measure_ms devolve número finito?
    6. evaluate_task fecha?

Uso:
    python tests/_probe_cpp_smoke.py            # primeira tarefa da amostra cpp
    python tests/_probe_cpp_smoke.py --task 2   # outra tarefa
"""
import argparse
import json
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import benchmarks.effibenchx as ebx  # noqa: E402

SAMPLE = ROOT / "benchmarks" / "effibenchx_sample_cpp.json"


def step(n, titulo):
    print(f"\n=== [{n}] {titulo} ===")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--task", type=int, default=0)
    a = ap.parse_args()

    if not SAMPLE.exists():
        print(f"amostra ausente: {SAMPLE}")
        print("rode antes: python benchmarks/effibenchx.py --collect 3 --lang cpp")
        return 2

    tasks = json.loads(SAMPLE.read_text(encoding="utf-8"))
    t = tasks[a.task]
    print(f"tarefa {t['id']} ({t['title']}) lang={t.get('lang')} "
          f"pool={t.get('n_pool')}")

    # ---------------------------------------------------------------- 1
    step(1, "compilador")
    cc = ebx.DEFAULT_CPP
    print(f"  caminho: {cc}")
    print(f"  existe : {Path(cc).exists()}")
    try:
        v = subprocess.run([cc, "--version"], capture_output=True, text=True,
                           encoding="utf-8", errors="replace", timeout=60)
        print(f"  rc={v.returncode} primeira_linha={v.stdout.splitlines()[:1]}")
        if v.returncode != 0:
            print(f"  stderr={v.stderr[:400]}")
    except (OSError, subprocess.SubprocessError) as e:
        print(f"  NAO EXECUTA: {type(e).__name__}: {e}")
        return 1

    # ---------------------------------------------------------------- 2
    step(2, "compilacao do humano")
    wd = ROOT / ".scratch" / f"probe2_{t['id']}"
    wd.mkdir(parents=True, exist_ok=True)
    import hashlib
    dg = hashlib.md5(t["human_code"].encode("utf-8")).hexdigest()[:16]
    exe = ebx._compile_cpp(t["human_code"], wd, "human", cc)
    diag = ebx._COMPILE_DIAG.get((dg, str(wd)))
    print(f"  exe={exe}")
    print(f"  rc={diag and diag['rc']}")
    if diag and diag.get("stderr"):
        print(f"  stderr (ultimas linhas):\n{diag['stderr'][-800:]}")
    if exe is None:
        print("\n>> CAUSA: o código humano NAO COMPILA. Nada abaixo importa.")
        return 1

    # ---------------------------------------------------------------- 3
    step(3, "execucao de um teste privado")
    pub, priv = ebx.split_tests(t["tests_pool"])
    ev = ebx._Eval(t["evaluator"])
    tl = t["time_limit_s"]
    out, st, ms = ebx.run_code(t["human_code"], priv[0].get("input", ""), tl, wd,
                               "p3", "cpp", cc)
    print(f"  status={st} ms={ms:.0f}")
    print(f"  esperado={priv[0].get('output', '')[:70]!r}")
    print(f"  obtido  ={out[:70]!r}")
    print(f"  evaluator={ev(priv[0].get('output', ''), out)}")
    if st != "ok":
        print("\n>> CAUSA: o binário compila mas nao EXECUTA (status acima).")
        return 1

    # ---------------------------------------------------------------- 4
    step(4, "publicos (alimentam o ranking)")
    falhas = []
    for i, tc in enumerate(pub):
        o, s, _ = ebx.run_code(t["human_code"], tc.get("input", ""), tl, wd,
                               f"p4_{i}", "cpp", cc)
        if s != "ok" or not ev(tc.get("output", ""), o):
            falhas.append((i, s, tc.get("output", "")[:50], o[:50],
                           len(tc.get("input") or "")))
    print(f"  {len(pub) - len(falhas)}/{len(pub)} passam")
    for f in falhas[:3]:
        print(f"  falha i={f[0]} status={f[1]} input_len={f[4]}")
        print(f"    esperado={f[2]!r}")
        print(f"    obtido  ={f[3]!r}")

    # ---------------------------------------------------------------- 5
    step(5, "measure_ms")
    m, sts = ebx.measure_ms(t["human_code"], priv, tl, wd, "p5", lang="cpp",
                            cc=cc, _diag=True)
    print(f"  ms={m} status={sts}")
    if m == float("inf"):
        print("\n>> CAUSA: a MEDIÇÃO falhou. Com a correcao de opt1 (corretude-only)")
        print("   isto agora aparece como timing_ok=False, nao como resposta errada.")

    # ---------------------------------------------------------------- 6
    step(6, "evaluate_task completo")
    r = ebx.evaluate_task(t, [t["human_code"]], isolate=False)
    for k in ("opt1", "timing_ok", "human_ms", "best_ms", "efficiency_vs_human"):
        print(f"  {k}={r.get(k)}")
    print(f"  diag={r['diag']}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
