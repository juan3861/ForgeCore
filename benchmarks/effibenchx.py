#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Harness do EffiBench-X para o ForgeCore — Fase A do plano competitivo.

Objetivo: produzir um OPT@k comparável com o publicado pelo EffiSkill (arXiv
2603.27850), que é a literatura mais próxima do projeto. Sem isso, todo o resto é
opinião sobre um kernel de brinquedo.

Protocolo (EffiSkill): k=8 candidatos; ranking por testes PÚBLICOS (20%); avaliação
final nos PRIVADOS (80%); divisão determinística por semente. Reporta-se OPT@k
(fração de tarefas cujo melhor candidato do ranking passa nos privados) e a eficiência
contra a solução humana (o baseline oficial do benchmark).

Desvios do protocolo oficial, declarados:
- O benchmark gera POÇOS enormes de testes (uma tarefa tem 7,2 milhões). Rodar todos
  por candidato é inviável, então amostra-se 100 por tarefa (20 públicas/80 privadas)
  de forma determinística. O official runner roda o poço inteiro com early_stop.
- C++ é suportado via g++ (GCC 16.2 winlibs — tem `bits/stdc++.h`, que 4/6 tarefas do
  dataset exigem); clang++ (llvm-mingw) é fallback para o que não usa header GCC.
  Compila com `-O3 -march=native -static`.

Uso:
    python benchmarks/effibenchx.py --collect 20      # baixa e recorta amostra
    python benchmarks/effibenchx.py --run --limit 5   # roda o protocolo
"""

import argparse
import json
import os
import random
import re
import statistics
import subprocess
import sys
import time
import urllib.parse
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

SAMPLE_FILE = Path(__file__).resolve().parent / "effibenchx_sample.json"
API = "https://datasets-server.huggingface.co/rows"
DATASET = "EffiBench/effibench-x"
N_PUBLIC = 20
N_PRIVATE = 80
SEED = 42


# ---------------------------------------------------------------- download
def _fetch(url: str) -> bytes:
    req = urllib.request.Request(url, headers={"User-Agent": "forgecore-bench/0.1"})
    # localhost não passa por proxy (mesma lição do ProposerAgent)
    if urllib.parse.urlparse(url).hostname in ("127.0.0.1", "localhost", "::1"):
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        with opener.open(req, timeout=120) as r:
            return r.read()
    with urllib.request.urlopen(req, timeout=120) as r:
        return r.read()


# # FIX (medido na validação de 16/11): 4 das 6 tarefas C++ do EffiBench-X usam
# `#include <bits/stdc++.h>` — header EXCLUSIVO do GCC. O clang do llvm-mingw não o
# tem e reprova com compile_error (era a causa-raiz real do "C++ 0/3"). O gcc-16.2.0
# winlibs TEM o header e compila tudo. Ordem: g++ (GCC, completo) -> clang++.
_CPP_CANDIDATES = [
    r"F:/tools/gcc-16.2.0/mingw64/bin/g++.exe",
    r"F:/tools/llvm-mingw-20260922-ucrt-x86_64/bin/clang++.exe",
]


def _default_cpp() -> str:
    for c in _CPP_CANDIDATES:
        if os.path.exists(c):
            return c
    return _CPP_CANDIDATES[-1]


DEFAULT_CPP = _default_cpp()

# Shim bits/stdc++.h para clang/libc++ (não tem o agregador do GCC).
CPP_SHIM_DIR = Path(__file__).resolve().parent.parent / "cpp_shim"


def _trim(row: dict, lang: str = "python3") -> dict:
    """Mantém só o que o harness usa: uma linha crua tem ~1,8MB de poço de testes."""
    sol = (row.get("solutions") or {}).get(lang) or {}
    pool = row.get("generated_tests") or []
    if isinstance(pool, str):
        # O dataset guarda o poço como string JSON, não como lista.
        try:
            pool = json.loads(pool)
        except ValueError:
            pool = []
    return {
        "id": row["id"],
        "title": row.get("title"),
        "description": (row.get("description") or "")[:4000],
        # # FIX (medido): usar o limite do problema (2s, pensado para C++) fazia a
        # solução HUMANA falhar por timeout nos testes grandes. O runner oficial usa
        # `time_limit=10` como default e `early_stop=False` — é isso que se segue.
        "time_limit_s": 10.0,
        "human_code": sol.get("code"),
        "lang": lang,
        "evaluator": row.get("evaluator"),
        "generator": row.get("test_case_generator"),
        "n_pool": len(pool),
        "tests_pool": pool,
    }


def collect(target: int = 20, offset: int = 0, lang: str = "python3") -> list:
    """Percorre a API do Hugging Face até reunir `target` tarefas com solução em `lang`.

    Uma linha crua custa ~1,8MB; baixar as 623 seria ~1,2GB. Por isso paramos no alvo.
    """
    out, seen, off = [], set(), offset
    while len(out) < target and off < 700:
        length = 10
        url = (f"{API}?dataset={urllib.parse.quote(DATASET)}&config=default"
               f"&split=test&offset={off}&length={length}")
        data = json.loads(_fetch(url).decode("utf-8"))
        rows = data.get("rows") or []
        if not rows:
            break
        for r in rows:
            row = r["row"]
            if row["id"] in seen:
                continue
            seen.add(row["id"])
            if row.get("type") != "io":
                continue
            if not ((row.get("solutions") or {}).get(lang) or {}).get("code"):
                continue
            t = _trim(row, lang)
            if t["human_code"] and t["evaluator"] and t["tests_pool"] and \
                    isinstance(t["tests_pool"][0], dict):
                out.append(t)
            if len(out) >= target:
                break
        off += length
        print(f"  varrido até offset {off}: {len(out)} tarefas úteis", flush=True)
    return out


# ---------------------------------------------------------------- split
def split_tests(tests, n_public=N_PUBLIC, n_private=N_PRIVATE, seed=SEED):
    """Amostra determinística do poço: (públicas, privadas).

    # NOVO: a divisão é por semente e NUNCA pelo conteúdo — se o ranking pudesse ver
    # os testes privados, OPT@k viraria memorização.
    """
    rng = random.Random(seed)
    pool = list(tests)
    rng.shuffle(pool)
    pub = pool[:n_public]
    priv = pool[n_public:n_public + n_private]
    return pub, priv


# ---------------------------------------------------------------- execução
_EXE_CACHE = {}
_COMPILE_DIAG = {}   # key -> {"rc", "stderr", "exe"} — sem isso a falha é muda

# Nível de isolamento efetivamente usado na última corretude. Mesma filosofia do
# `env_id`: o veredito carrega COMO foi obtido, não só o quê.
ISO_NONE = "not_isolated"
_LAST_ISOLATION = None


def _compile_cpp(code: str, workdir: Path, tag: str, cc: str):
    """Compila UMA vez por (código, compilador). Recompilar por teste custaria 100x."""
    import hashlib
    # # FIX: a chave NÃO pode incluir a tag por teste — cada teste criava uma chave
    # nova e recompilava 100x por candidato (o smoke travava em 10min).
    # # FIX (estrutural): o nome do artefato vem do HASH, não da tag. Antes a chave era
    # (md5, workdir) mas o binário se chamava workdir/<tag>.bin.exe — então quem batia
    # no cache recebia o caminho de OUTRA tag, e um workdir reaproveitado podia servir
    # um binário obsoleto. Nomear pelo hash faz chave e caminho serem a mesma coisa.
    digest = hashlib.md5(code.encode("utf-8")).hexdigest()[:16]
    key = (digest, str(workdir))
    if key in _EXE_CACHE:
        return _EXE_CACHE[key]
    src = workdir / f"src_{digest}.cpp"
    exe = workdir / f"bin_{digest}.exe"
    src.write_text(code, encoding="utf-8")
    try:
        # # FIX (medido): sem -static, o binário morre com STATUS_DLL_NOT_FOUND
        # (0xC0000135) — o runtime C++ do LLVM não está no PATH do processo que executa.
        # # FIX (medido na validação 16/11): g++ escreve intermediários (.s) no TMP,
        # que pode apontar para um diretório negado pelo sandbox (E:\ROTOR_~1). TMP/
        # TEMP locais ao workdir + -pipe eliminam a classe inteira do problema.
        env = dict(os.environ, TMP=str(workdir), TEMP=str(workdir), TMPDIR=str(workdir))
        argv = [cc, "-O3", "-march=native", "-static", "-pipe"]
        if CPP_SHIM_DIR.exists():
            # Injeta shim com bits/stdc++.h completo (inclui <cassert>, <cmath>, etc. para g++ e clang++)
            argv += ["-isystem", str(CPP_SHIM_DIR)]
        if os.name == "nt":
            if "getchar_unlocked" in code and not re.search(r"\bgetchar_unlocked\s*\([^)]*\)\s*\{", code):
                argv.append("-Dgetchar_unlocked=_getchar_nolock")
            if "putchar_unlocked" in code and not re.search(r"\bputchar_unlocked\s*\([^)]*\)\s*\{", code):
                argv.append("-Dputchar_unlocked=_putchar_nolock")
        argv += [str(src), "-o", str(exe)]
        proc = subprocess.run(argv, capture_output=True, text=True, encoding="utf-8",
                              errors="replace", timeout=120, env=env)
    except (OSError, subprocess.SubprocessError) as e:
        _COMPILE_DIAG[key] = {"rc": None, "stderr": f"{type(e).__name__}: {e}", "exe": None}
        _EXE_CACHE[key] = None
        return None
    ok = proc.returncode == 0 and exe.exists()
    _COMPILE_DIAG[key] = {"rc": proc.returncode,
                          "stderr": (proc.stderr or "")[-1200:],
                          "exe": str(exe) if ok else None}
    _EXE_CACHE[key] = exe if ok else None
    return _EXE_CACHE[key]


def _run_proc(argv, stdin_data: str, timeout_s: float):
    t0 = time.perf_counter()
    try:
        # # FIX: `text=True` sem encoding usa o code page ANSI do Windows (cp936 aqui).
        # Um único byte não-ASCII na saída do candidato levanta UnicodeDecodeError —
        # que NÃO é OSError, então escapava do except e derrubava a tarefa inteira em
        # vez de reprovar um teste. UTF-8 com replace torna a saída sempre legível.
        proc = subprocess.run(argv, input=stdin_data, capture_output=True,
                              text=True, encoding="utf-8", errors="replace",
                              timeout=timeout_s)
        return proc.stdout, ("ok" if proc.returncode == 0 else "crash"), (time.perf_counter() - t0) * 1000
    except subprocess.TimeoutExpired:
        return "", "timeout", (time.perf_counter() - t0) * 1000
    except (OSError, ValueError):
        return "", "crash", 0.0


def run_code(code: str, stdin_data: str, timeout_s: float, workdir: Path, tag: str,
             lang: str = "python3", cc: str = None):
    """Roda o programa com stdin e devolve (saida, status, ms). status: ok|timeout|crash|compile_error."""
    if lang == "cpp":
        exe = _compile_cpp(code, workdir, tag, cc or DEFAULT_CPP)
        if exe is None:
            return "", "compile_error", 0.0
        return _run_proc([str(exe)], stdin_data, timeout_s)
    if lang in ("javascript", "js"):
        p = workdir / f"{tag}.js"
        p.write_text(code, encoding="utf-8")
        return _run_proc(["node", str(p)], stdin_data, timeout_s)
    if lang in ("golang", "go"):
        import hashlib as _hl
        dg = _hl.md5(code.encode("utf-8")).hexdigest()[:16]
        exe = workdir / f"go_bin_{dg}.exe"
        if not exe.exists():
            p = workdir / f"go_src_{dg}.go"
            p.write_text(code, encoding="utf-8")
            b = subprocess.run(["go", "build", "-o", str(exe), str(p)], capture_output=True, text=True, timeout=45)
            if b.returncode != 0:
                return "", "compile_error", 0.0
        return _run_proc([str(exe)], stdin_data, timeout_s)
    if lang == "java":
        import hashlib as _hl
        dg = _hl.md5(code.encode("utf-8")).hexdigest()[:16]
        cls_m = re.search(r"\bpublic\s+class\s+([A-Za-z_]\w*)", code)
        cls_name = cls_m.group(1) if cls_m else "Main"
        jdir = workdir / f"java_cache_{dg}"
        jdir.mkdir(parents=True, exist_ok=True)
        jfile = jdir / f"{cls_name}.java"
        clsfile = jdir / f"{cls_name}.class"
        if not clsfile.exists():
            jfile.write_text(code, encoding="utf-8")
            c = subprocess.run(["javac", str(jfile)], capture_output=True, text=True, timeout=45)
            if c.returncode != 0:
                return "", "compile_error", 0.0
        eff_to = max(float(timeout_s), 12.0 if os.name == "nt" else 6.0)
        return _run_proc(["java", "-XX:+TieredCompilation", "-XX:TieredStopAtLevel=1", "-cp", str(jdir), cls_name], stdin_data, eff_to)
    p = workdir / f"{tag}.py"
    p.write_text(code, encoding="utf-8")
    return _run_proc([sys.executable, str(p)], stdin_data, timeout_s)


class _Eval:
    """Materializa o `evaluate` da tarefa uma vez. É código do dataset, confiado aqui
    porque é a definição oficial de corretude — não é código do candidato."""

    def __init__(self, code: str):
        ns = {}
        exec(code, ns)
        self.fn = ns["evaluate"]

    def __call__(self, expected: str, got: str) -> bool:
        try:
            return bool(self.fn(expected, got))
        except Exception:
            return False


_JAVA_BATCH_DRIVER_SRC = """import java.io.*;
import java.net.*;
import java.nio.file.*;
import java.nio.charset.StandardCharsets;
import java.lang.reflect.*;

public class _ForgeJavaBatchDriver {
    public static void main(String[] args) throws Exception {
        String clsName = args[0];
        int count = Integer.parseInt(args[1]);
        File dir = new File(args[2]);
        PrintStream origOut = System.out;
        InputStream origIn = System.in;
        for (int i = 0; i < count; i++) {
            byte[] inBytes = Files.readAllBytes(new File(dir, "in_" + i + ".txt").toPath());
            System.setIn(new ByteArrayInputStream(inBytes));
            ByteArrayOutputStream baos = new ByteArrayOutputStream();
            PrintStream ps = new PrintStream(baos, true, "UTF-8");
            System.setOut(ps);
            String status = "ok";
            try (URLClassLoader loader = new URLClassLoader(new URL[]{dir.toURI().toURL()}, ClassLoader.getPlatformClassLoader())) {
                Class<?> c = Class.forName(clsName, true, loader);
                Method m = c.getMethod("main", String[].class);
                m.setAccessible(true);
                m.invoke(null, (Object) new String[0]);
            } catch (Throwable t) {
                status = "crash";
            } finally {
                ps.flush();
                System.setOut(origOut);
                System.setIn(origIn);
            }
            Files.write(new File(dir, "out_" + i + ".txt").toPath(), baos.toByteArray());
            Files.write(new File(dir, "st_" + i + ".txt").toPath(), status.getBytes(StandardCharsets.UTF_8));
        }
    }
}
"""


def _run_java_batch_host(code: str, tests, timeout_s: float, workdir: Path, tag: str):
    """Executa todos os casos de teste Java em uma única JVM com URLClassLoader isolado por caso."""
    import hashlib as _hl
    import shutil as _sh
    dg = _hl.md5(code.encode("utf-8")).hexdigest()[:16]
    cls_m = re.search(r"\bpublic\s+class\s+([A-Za-z_]\w*)", code)
    cls_name = cls_m.group(1) if cls_m else "Main"
    jdir = workdir / f"java_cache_{dg}"
    jdir.mkdir(parents=True, exist_ok=True)
    jfile = jdir / f"{cls_name}.java"
    clsfile = jdir / f"{cls_name}.class"
    if not clsfile.exists():
        jfile.write_text(code, encoding="utf-8")
        c = subprocess.run(["javac", str(jfile)], capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=45)
        if c.returncode != 0:
            return [("", "compile_error") for _ in tests]
    drv_java = jdir / "_ForgeJavaBatchDriver.java"
    drv_cls = jdir / "_ForgeJavaBatchDriver.class"
    if not drv_cls.exists():
        drv_java.write_text(_JAVA_BATCH_DRIVER_SRC, encoding="utf-8")
        c2 = subprocess.run(["javac", str(drv_java)], capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=45)
        if c2.returncode != 0:
            return None
    bdir = workdir / f"jbatch_{tag}_{dg}"
    bdir.mkdir(parents=True, exist_ok=True)
    for p in jdir.glob("*.class"):
        _sh.copy2(p, bdir / p.name)
    for i, tc in enumerate(tests):
        (bdir / f"in_{i}.txt").write_text(tc.get("input", ""), encoding="utf-8")
    total_to = max(30.0, min(180.0, len(tests) * max(1.0, float(timeout_s) * 0.5)))
    try:
        proc = subprocess.run(
            ["java", "-XX:+TieredCompilation", "-XX:TieredStopAtLevel=1", "-cp", str(jdir), "_ForgeJavaBatchDriver", cls_name, str(len(tests)), str(bdir)],
            capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=total_to,
        )
        if proc.returncode != 0:
            return None
    except Exception:
        return None
    out_list = []
    for i in range(len(tests)):
        out_p = bdir / f"out_{i}.txt"
        st_p = bdir / f"st_{i}.txt"
        if not out_p.exists() or not st_p.exists():
            return None
        out_list.append((out_p.read_text(encoding="utf-8", errors="replace"), st_p.read_text(encoding="utf-8", errors="replace").strip()))
    return out_list


def correct_rate(code: str, tests, evaluator, timeout_s, workdir, tag,
                 lang="python3", cc=None, isolate=False, _diag: bool = False):
    """Fração de testes que passam, com early_stop (convenção do benchmark).

    # NOVO: com isolate=True, a corretude roda dentro do jail da TITAN
    # (sandbox_bridge). O TEMPO continua cru no host — o jail corromperia a
    # medição, e medição é o único ativo inegociável deste projeto.
    """
    global _LAST_ISOLATION
    if not tests:
        return 0.0, 0
    if isolate:
        return _correct_rate_isolated(code, tests, evaluator, timeout_s, workdir, tag, lang=lang, _diag=_diag)
    # Caminho sem jail — declarado, não escondido.
    _LAST_ISOLATION = "raw_subprocess"
    if lang == "java" and len(tests) > 1:
        jbatch = _run_java_batch_host(code, tests, timeout_s, workdir, tag)
        if jbatch is not None:
            passed = 0
            first_fail = None
            for i, (tc, (out, status)) in enumerate(zip(tests, jbatch)):
                ok = status == "ok" and evaluator(tc.get("output", ""), out)
                if ok:
                    passed += 1
                elif first_fail is None:
                    first_fail = {"i": i, "status": status,
                                  "expected": (tc.get("output") or "")[:60],
                                  "got": (out or "")[:60],
                                  "input_len": len(tc.get("input") or "")}
            rate = passed / len(tests)
            if _diag:
                return rate, len(tests), first_fail
            return rate, len(tests)
    # # FIX: o runner oficial usa early_stop=False e conta a fração que passa. O
    # early_stop era uma otimização minha que mudava a semântica do veredito.
    passed = 0
    first_fail = None
    for i, tc in enumerate(tests):
        out, status, _ = run_code(code, tc.get("input", ""), timeout_s, workdir,
                                  f"{tag}_{i}", lang, cc)
        ok = status == "ok" and evaluator(tc.get("output", ""), out)
        if ok:
            passed += 1
        elif first_fail is None:
            first_fail = {"i": i, "status": status,
                          "expected": (tc.get("output") or "")[:60],
                          "got": (out or "")[:60],
                          "input_len": len(tc.get("input") or "")}
    rate = passed / len(tests)
    if _diag:
        return rate, len(tests), first_fail
    return rate, len(tests)


def _correct_rate_isolated(code, tests, evaluator, timeout_s, workdir, tag, lang="python3", _diag: bool = False):
    """Corretude em LOTE: um boot do jail por candidato, não por teste.

    Suporta Python, C++ e Node.js (`javascript`) dentro do jail TITAN; Go/Java declaram
    fallback honesto caso runtime falte na WSL2.
    """
    from sandbox_bridge import run_batch_isolated
    global _LAST_ISOLATION
    cand_dir = workdir / f"cand_{tag}"
    cand_dir.mkdir(parents=True, exist_ok=True)
    if lang == "cpp":
        ext = "cpp"
    elif lang in ("javascript", "js"):
        ext = "js"
    elif lang in ("golang", "go"):
        ext = "go"
    elif lang == "java":
        cls_m = re.search(r"\bpublic\s+class\s+([A-Za-z_]\w*)", code)
        cls_name = cls_m.group(1) if cls_m else "Main"
        prog_name = f"{cls_name}.java"
        (cand_dir / prog_name).write_text(code, encoding="utf-8")
        ext = None
    else:
        ext = "py"
    if ext is not None:
        prog_name = f"candidate.{ext}"
        (cand_dir / prog_name).write_text(code, encoding="utf-8")
    runs = [{"i": j, "prog": prog_name,
             "stdin": tc.get("input", ""), "timeout_s": timeout_s}
            for j, tc in enumerate(tests)]
    # total: soma dos testes + folga do boot do jail
    res = run_batch_isolated(cand_dir, runs,
                             timeout_total=int(sum(r["timeout_s"] for r in runs)) + 120)
    _LAST_ISOLATION = res.get("isolation", ISO_NONE)
    passed = 0
    first_fail = None
    for j, tc in enumerate(tests):
        got = res["results"][j]["stdout"] if j < len(res["results"]) else None
        if got is not None and evaluator(tc.get("output", ""), got):
            passed += 1
        elif first_fail is None:
            first_fail = {"i": j, "status": res["results"][j].get("status")
                          if j < len(res["results"]) else "missing",
                          "expected": (tc.get("output") or "")[:60],
                          "got": (got or "")[:60],
                          "input_len": len(tc.get("input") or "")}
    # # FIX: a versão anterior fazia `res.setdefault(...)` num dict local que era
    # descartado em seguida — o veredito NUNCA carregava o nível de isolamento, que
    # é a regra central da integração com a TITAN.
    if _diag:
        return passed / len(tests), len(tests), first_fail
    return passed / len(tests), len(tests)


def measure_ms(code: str, tests, timeout_s, workdir, tag, reps=3,
               lang="python3", cc=None, _diag=False):
    """Mediana do tempo por execução nas primeiras `reps` provas.

    `_diag=True` devolve também os status observados — sem isso, `inf` é
    indistinguível entre "compilou e morreu", "estourou o tempo" e "nenhum teste".
    """
    times, statuses = [], []
    for i, tc in enumerate(tests[:reps]):
        _, status, ms = run_code(code, tc.get("input", ""), timeout_s, workdir,
                                 f"{tag}_m{i}", lang, cc)
        statuses.append(status)
        if status == "ok":
            times.append(ms)
    ms = statistics.median(times) if times else float("inf")
    return (ms, statuses) if _diag else ms


# ---------------------------------------------------------------- protocolo
def evaluate_task(task: dict, candidates, k: int = 8,
                  isolate: bool = False) -> dict:
    """Protocolo OPT@k para UMA tarefa.

    Ranking pelas públicas (corretude primeiro, depois velocidade); o melhor vai para
    as privadas. A corretude final é nos privados — nunca no que o ranking viu.
    """
    workdir = Path(ROOT) / ".scratch" / f"ebx_{task['id']}"
    workdir.mkdir(parents=True, exist_ok=True)
    pub, priv = split_tests(task["tests_pool"])
    ev = _Eval(task["evaluator"])
    tl = task["time_limit_s"]
    lang = task.get("lang", "python3")
    cc = DEFAULT_CPP if lang == "cpp" else None

    ranked = []
    for i, code in enumerate(candidates[:k]):
        ret = correct_rate(code, pub, ev, tl, workdir, f"cand{i}", lang, cc,
                           isolate=isolate, _diag=True)
        rate, n = ret[0], ret[1]
        first_fail = ret[2] if len(ret) > 2 else None
        ms = (measure_ms(code, pub, tl, workdir, f"cand{i}", lang=lang, cc=cc)
              if rate == 1.0 else float("inf"))
        ranked.append({"idx": i, "public_rate": rate, "ms": ms, "first_fail": first_fail})
    ranked.sort(key=lambda r: (-r["public_rate"], r["ms"]))

    diag = {"public_rate": ranked[0]["public_rate"] if ranked else None,
            "ranked_ms": ranked[0]["ms"] if ranked else None,
            "first_public_fail": (ranked[0].get("first_fail") if ranked else None)}
    best = None
    for r in ranked:
        code = candidates[r["idx"]]
        ret = correct_rate(code, priv, ev, tl, workdir, f"priv{r['idx']}",
                           lang, cc, isolate=isolate, _diag=True)
        rate, n = ret[0], ret[1]
        priv_fail = ret[2] if len(ret) > 2 else None
        if r is ranked[0]:
            diag["private_rate"] = rate
            if priv_fail:
                diag["first_private_fail"] = priv_fail
        if rate == 1.0:
            ms, sts = measure_ms(code, priv, tl, workdir, f"privbest{r['idx']}",
                                 lang=lang, cc=cc, _diag=True)
            diag["best_ms"] = ms
            diag["best_ms_status"] = sts
            best = {"idx": r["idx"], "ms": ms}
            break
        if best is None:
            best = {"idx": r["idx"], "ms": float("inf"), "private_rate": rate}

    human_ms, human_sts = measure_ms(task["human_code"], priv, tl, workdir, "human",
                                     lang=lang, cc=cc, _diag=True)
    diag["human_ms"] = human_ms
    diag["human_ms_status"] = human_sts
    diag["isolation"] = _LAST_ISOLATION or ISO_NONE
    if lang == "cpp":
        import hashlib
        dg = hashlib.md5(task["human_code"].encode("utf-8")).hexdigest()[:16]
        diag["human_compile"] = _COMPILE_DIAG.get((dg, str(workdir)))

    # # FIX (protocolo): OPT@k no EffiBench-X é "o melhor candidato do ranking passa
    # em TODOS os privados" — corretude, e só isso. A versão anterior exigia `ms`
    # finito, o que convertia uma falha do MEDIDOR em veredito de resposta errada.
    # Esse é precisamente o modo de falha que este projeto existe para não ter: um
    # número plausível que mente. Agora o tempo tem campo próprio (`timing_ok`) e a
    # eficiência só é reportada quando os dois tempos existem de fato.
    opt1 = bool(best and best.get("private_rate", 1.0) == 1.0)
    best_ms = (best or {}).get("ms")
    timing_ok = bool(opt1 and best_ms is not None and best_ms != float("inf"))
    diag["timing_ok"] = timing_ok
    return {
        "id": task["id"],
        "title": task["title"],
        "opt1": opt1,
        "timing_ok": timing_ok,
        "best_rank": (best or {}).get("idx"),
        "human_ms": round(human_ms, 2) if human_ms != float("inf") else None,
        "best_ms": round(best_ms, 2) if timing_ok else None,
        "efficiency_vs_human": (round(human_ms / best_ms, 3)
                                if timing_ok and human_ms else None),
        "n_candidates": len(candidates[:k]),
        "diag": diag,
    }


# ---------------------------------------------------------------- CLI
def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--collect", type=int, default=0, help="baixa N tarefas e sai")
    ap.add_argument("--lang", default="python3", choices=["python3", "cpp", "javascript", "golang", "java"],
                    help="linguagem da amostra (a coleta grava o idioma no arquivo)")
    ap.add_argument("--run", action="store_true", help="roda o protocolo")
    ap.add_argument("--smoke", action="store_true", help="valida o protocolo com a própria solução humana")
    ap.add_argument("--limit", type=int, default=5)
    ap.add_argument("--offset", type=int, default=0)
    ap.add_argument("--isolate", action="store_true",
                    help="corretude dentro do jail TITAN; tempo continua cru no host")
    ap.add_argument("--proposer", action="store_true",
                    help="aciona o AetherMind ProposerAgent (Qwen 600M em :8088) para expandir cobertura")
    ap.add_argument("--probe", action="store_true",
                    help="diagnóstico detalhado da primeira tarefa (mostra cada falha)")
    a = ap.parse_args()

    if a.collect:
        tasks = collect(a.collect, a.offset, a.lang)
        destino = SAMPLE_FILE.with_name(f"effibenchx_sample_{a.lang}.json")
        destino.write_text(json.dumps(tasks, ensure_ascii=False, indent=1),
                           encoding="utf-8")
        print(f"\n{len(tasks)} tarefas salvas em {destino}")
        return 0

    origem = SAMPLE_FILE.with_name(f"effibenchx_sample_{a.lang}.json")
    if not a.run or not origem.exists():
        print("nada para fazer: use --collect N primeiro, depois --run")
        return 2

    tasks = json.loads(origem.read_text(encoding="utf-8"))[a.offset:a.offset + a.limit]

    if a.probe:
        # Diagnóstico de uma tarefa: mostra a primeira falha em públicos e privados,
        # testa run_code isoladamente, e imprime o evaluate_task completo.
        t = tasks[0]
        print(f"=== PROBE: tarefa {t['id']} ({t['title']}) lang={t.get('lang')} ===")
        pub, priv = split_tests(t["tests_pool"])
        wd = Path(ROOT) / ".scratch" / f"probe_{t['id']}"
        wd.mkdir(parents=True, exist_ok=True)
        ev = _Eval(t["evaluator"])
        tl = t["time_limit_s"]
        lang = t.get("lang", "python3")
        cc = DEFAULT_CPP if lang == "cpp" else None
        print(f"\n-- compilacao do humano --")
        out0, st0, ms0 = run_code(t["human_code"], pub[0].get("input", ""), tl, wd,
                                  "probe0", lang, cc)
        print(f"  status={st0} ms={ms0:.0f} saida={out0[:80]!r}")
        print(f"  esperado={pub[0].get('output','')[:80]!r}")
        print(f"  evaluator={ev(pub[0].get('output',''), out0)}")
        print(f"\n-- evaluate_task completo --")
        r = evaluate_task(t, [t["human_code"]], isolate=a.isolate)
        import pprint
        pprint.pprint(r)
        return 0

    # # NOVO: o gerador de candidatos é o FORGECORE sem modelo (banco mecânico +
    # biblioteca). A comparação com EffiSkill é: destilar sem executar vs. otimizar
    # com execução. Ligar o modelo depois é uma flag, não um retrabalho.
    if a.smoke:
        # Teste de fumaça do protocolo: a solução humana contra ela mesma. Tem que dar
        # OPT@1 verdadeiro e eficiência 1,0x. Se falhar, o harness está errado — não o
        # candidato. Valida split, execução, evaluator e medição sem afirmar nada sobre
        # capacidade de otimização.
        resultados = []
        for t in tasks:
            r = evaluate_task(t, [t["human_code"]], isolate=a.isolate)
            resultados.append(r)
            print(f"  [{r['id']}] OPT@1={r['opt1']} timing_ok={r['timing_ok']} "
                  f"efic={r['efficiency_vs_human']} iso={r['diag'].get('isolation')} "
                  f"diag={r['diag']}")
        # O smoke só está verde se a CORRETUDE e a MEDIÇÃO passarem. Separá-las no
        # resultado é o que permite dizer "o candidato está certo, o medidor quebrou"
        # em vez de reportar 0% de acerto — que foi o erro da rodada anterior.
        corretos = [r for r in resultados if r["opt1"]]
        medidos = [r for r in resultados if r["timing_ok"]]
        ok = len(corretos) == len(resultados) and len(medidos) == len(resultados)
        print(f"\n[smoke] {len(resultados)} tarefas: {'PASSOU' if ok else 'FALHOU'} "
              f"(corretude {len(corretos)}/{len(resultados)}, "
              f"medição {len(medidos)}/{len(resultados)})")
        if len(corretos) > len(medidos):
            print("[smoke] a corretude passou e a MEDIÇÃO falhou — o defeito está no")
            print("        caminho de tempo (compile/exec), não no candidato.")
        return 0 if ok else 1

    from mechanical_bank import propose as bank_propose

    # # FIX: o banco mecânico era chamado com "python" FIXO, mesmo numa amostra C++.
    # Em C++ o `ast.parse` levanta SyntaxError, o banco devolve vazio e o relatório
    # culpava a "cobertura do domínio" — quando a linguagem simplesmente nunca foi
    # passada. `propose` conhece "python" e "c"; C++ usa o ramo "c" porque a
    # transformação é a mesma (laço de acumulação).
    _BANK_LANG = {"python3": "python", "python": "python", "cpp": "c", "c": "c", "javascript": "js", "js": "js", "golang": "go", "go": "go", "java": "java"}
    bank_lang = _BANK_LANG.get(tasks[0].get("lang", "python3"), "python")
    print(f"[banco] linguagem entregue ao banco mecanico: {bank_lang}")

    poly_bank = None
    if bank_lang in ("js", "go", "java"):
        try:
            from polyglot_engine import PolyglotBank
            poly_bank = PolyglotBank
        except Exception:
            poly_bank = None

    proposer_agent = None
    if getattr(a, "proposer", False):
        try:
            from aethermind_adapter import UniversalProposerAgent
            proposer_agent = UniversalProposerAgent(timeout_s=95)
            prof = proposer_agent.profile
            print(f"[proposer] UniversalProposerAgent ativo (model={prof['model_id']}, n_ctx={prof['n_ctx']}, max_slice={prof['max_input_chars']})")
        except Exception as e:
            print(f"[proposer] Falha ao instanciar UniversalProposerAgent: {e}")

    resultados, sem_candidatos = [], 0
    for t in tasks:
        t_lang = t.get("lang", "python3")
        if poly_bank is not None and t_lang in ("javascript", "golang", "java"):
            cands = [c for _, c in poly_bank.propose(t["human_code"], lang=bank_lang)]
        else:
            cands = [c for _, c in bank_propose(t["human_code"], "cpp" if t_lang == "cpp" else bank_lang)]
        if proposer_agent is not None and len(cands) < 1:
            print(f"  [{t['id']}] Acionando UniversalProposerAgent ({proposer_agent.profile['model_id']})...")
            try:
                llm_lang = {"cpp": "cpp", "javascript": "js", "golang": "go", "java": "java"}.get(t_lang, "python")
                llm_cands = proposer_agent.propose_parallel_candidates(t["human_code"], lang=llm_lang)
                for _, cand_src in llm_cands:
                    if cand_src and cand_src != t["human_code"]:
                        cands.append(cand_src)
                if not cands and len(t["human_code"]) > 1500 and llm_lang in ("python", "cpp"):
                    from aethermind_adapter import FunctionChunkDiffSlicer
                    chunk, fname, s_ln, e_ln = FunctionChunkDiffSlicer.extract_hot_function_chunk(t["human_code"], llm_lang)
                    if chunk and len(chunk) < len(t["human_code"]):
                        for _, ch_cand in proposer_agent.propose_parallel_candidates(chunk, lang=llm_lang, mcts_generations=1):
                            patched = t["human_code"].replace(chunk, ch_cand)
                            if patched != t["human_code"]:
                                cands.append(patched)
            except Exception as e:
                print(f"  [{t['id']}] Erro no ProposerAgent: {e}")

        cands = list(dict.fromkeys([t["human_code"]] + cands))
        if len(cands) < 2:
            sem_candidatos += 1
            print(f"  [{t['id']}] sem candidatos além do humano (cobertura)")
            continue
        r = evaluate_task(t, cands, isolate=a.isolate)
        resultados.append(r)
        print(f"  [{r['id']}] {r['title'][:30]:<30} OPT@1={r['opt1']} "
              f"timing_ok={r['timing_ok']} "
              f"humano={r['human_ms']}ms melhor={r['best_ms']}ms "
              f"efic={r['efficiency_vs_human']}")

    total = len(tasks)
    if total:
        cobertura = (total - sem_candidatos) / total
        print(f"\ncobertura da fonte de candidatos: {total - sem_candidatos}/{total} "
              f"({cobertura:.0%})")
    if resultados:
        taxa = sum(1 for r in resultados if r["opt1"]) / len(resultados)
        efic = [r["efficiency_vs_human"] for r in resultados if r["efficiency_vs_human"]]
        media = statistics.median(efic) if efic else 0
        print(f"OPT@1 (sobre as {len(resultados)} com candidatos): {taxa:.1%} | "
              f"eficiência mediana vs humano: {media:.3f}x")
    if sem_candidatos and not resultados:
        print("\n[achado] a camada determinística não produz candidatos neste domínio.")
        print("Isto é o que a Fase D (mineração offline) existe para resolver,")
        print("ou depende da decisão de ligar o modelo no Estágio 2.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
