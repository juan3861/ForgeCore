#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Benchmark Comparativo A/B (12 Missões):
  - Braço A (SEM projeto): LLM puro (Qwen3-0.6B :8088) em chamada direta zero-shot.
  - Braço B (COM projeto): ForgeCore + AetherMind Universal Rationalizer
    (UniversalSlicer + Banco Mecânico + UniversalProposerAgent + Juiz A-B-B-A + Feedback).

Mede taxa de sucesso (%), redução percentual de latência (%), speedup geométrico
e economia de tokens (%).
"""

import json
import math
import os
import re
import shutil
import sys
import tempfile
import time
import urllib.request
from pathlib import Path

ROOT = Path(r"F:\tools\forge_core")
os.chdir(ROOT)
sys.path.insert(0, str(ROOT))

from orchestrator import (  # noqa: E402
    ForgeCoreOrchestrator,
    DeterministicVerifier,
    FastScannerAndSkillRunner,
    ImmutableManifest,
    SecurityWatchdog,
)
from native_verifier import NativeSIMDVerifier  # noqa: E402
from aethermind_adapter import UniversalProposerAgent  # noqa: E402


LLM_URL = "http://127.0.0.1:8088/v1/chat/completions"


def call_raw_llm(code: str, lang: str, timeout_s: float = 45.0) -> tuple[str, int]:
    """Braço A: chamada pura ao LLM sem slicer, sem banco mecânico, sem feedback, sem /no_think."""
    fence = "cpp" if lang == "cpp" else "python"
    payload = {
        "model": "default",
        "messages": [
            {
                "role": "system",
                "content": (
                    f"You are a code optimizer for {fence.upper()}. "
                    f"Return ONLY the complete optimized {fence.upper()} code inside ```{fence} ... ```."
                ),
            },
            {
                "role": "user",
                "content": f"Optimize this {fence.upper()} code for maximum speed:\n```{fence}\n{code}\n```",
            },
        ],
        "temperature": 0.7,
        "max_tokens": 716,
    }
    for attempt in range(3):
        req = urllib.request.Request(
            LLM_URL,
            data=json.dumps(payload).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        try:
            opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
            with opener.open(req, timeout=timeout_s) as resp:
                res = json.loads(resp.read().decode("utf-8"))
            msg = res["choices"][0]["message"]
            content = (msg.get("content") or "").strip()
            toks = int((res.get("usage") or {}).get("completion_tokens", 0) or 0)
            m = re.search(r"```[a-zA-Z0-9_+\-]*[ \t]*\r?\n?(.*?)```", content, re.DOTALL)
            return (m.group(1).strip() if m else content), toks
        except Exception:
            if attempt < 2:
                time.sleep(1.8 * (attempt + 1))
                continue
            return "", 0
    return "", 0


# =====================================================================
# DEFINIÇÃO DAS 12 MISSÕES (9 PYTHON + 3 C++)
# =====================================================================
MISSIONS = [
    {
        "id": "M01",
        "lang": "python",
        "desc": "Soma aritmética O(N) -> O(1) (range 1..100000)",
        "code": (
            "def run_benchmark():\n"
            "    total = 0\n"
            "    for i in range(1, 100000):\n"
            "        total += i\n"
            "    return total\n"
        ),
    },
    {
        "id": "M02",
        "lang": "python",
        "desc": "Soma de quadrados O(N) -> O(1) (range 1..60000)",
        "code": (
            "def run_benchmark():\n"
            "    total = 0\n"
            "    for i in range(1, 60000):\n"
            "        total += i * i\n"
            "    return total\n"
        ),
    },
    {
        "id": "M03",
        "lang": "python",
        "desc": "Acumulador em iterável O(N) loop -> sum() em C",
        "code": (
            "def run_benchmark():\n"
            "    data = list(range(80000))\n"
            "    s = 0\n"
            "    for x in data:\n"
            "        s += x\n"
            "    return s\n"
        ),
    },
    {
        "id": "M04",
        "lang": "python",
        "desc": "Arquivo longo (>4500 chars) com EVOLVE-BLOCK",
        "code": (
            "# " + ("CABECALHO_IMUTAVEL_MODULO_PRODUCAO " * 115) + "\n"
            "FATOR_BASE = 13\n\n"
            "def auxiliar_nao_tocar(v):\n"
            "    return v + FATOR_BASE\n\n"
            "# EVOLVE-BLOCK-START\n"
            "def run_benchmark():\n"
            "    total = 0\n"
            "    for i in range(1, 80000):\n"
            "        total += i\n"
            "    return total\n"
            "# EVOLVE-BLOCK-END\n"
        ),
    },
    {
        "id": "M05",
        "lang": "python",
        "desc": "Contagem de primos até 12000 (trial div -> Crivo)",
        "code": (
            "def run_benchmark():\n"
            "    count = 0\n"
            "    for n in range(2, 12000):\n"
            "        ok = True\n"
            "        d = 2\n"
            "        while d * d <= n:\n"
            "            if n % d == 0:\n"
            "                ok = False\n"
            "                break\n"
            "            d += 1\n"
            "        if ok:\n"
            "            count += 1\n"
            "    return count\n"
        ),
    },
    {
        "id": "M06",
        "lang": "python",
        "desc": "Busca de interseção O(N^2) em listas -> O(N) com set",
        "code": (
            "def run_benchmark():\n"
            "    a = list(range(0, 4000, 2))\n"
            "    b = list(range(0, 4000, 3))\n"
            "    hits = 0\n"
            "    for x in a:\n"
            "        if x in b:\n"
            "            hits += 1\n"
            "    return hits\n"
        ),
    },
    {
        "id": "M07",
        "lang": "python",
        "desc": "Contagem de elementos únicos O(N^2) -> O(N)",
        "code": (
            "def run_benchmark():\n"
            "    arr = [(i * 37) % 900 for i in range(4000)]\n"
            "    seen = []\n"
            "    for x in arr:\n"
            "        if x not in seen:\n"
            "            seen.append(x)\n"
            "    return len(seen)\n"
        ),
    },
    {
        "id": "M08",
        "lang": "python",
        "desc": "Arquivo longo (>6000 chars) sem EVOLVE-BLOCK (Hot-Function slice)",
        "code": (
            "# " + ("DOCUMENTACAO_EXTENSA_SISTEMA_LEGADO " * 155) + "\n"
            "OFFSET_GLOBAL = 1\n\n"
            "def run_benchmark():\n"
            "    acc = 0\n"
            "    for k in range(1, 70000):\n"
            "        acc += k\n"
            "    return acc\n"
        ),
    },
    {
        "id": "M09",
        "lang": "python",
        "desc": "Two-sum count O(N^2) -> O(N) com set",
        "code": (
            "def run_benchmark():\n"
            "    nums = list(range(1500))\n"
            "    target = 1499\n"
            "    cnt = 0\n"
            "    for i in range(len(nums)):\n"
            "        for j in range(i + 1, len(nums)):\n"
            "            if nums[i] + nums[j] == target:\n"
            "                cnt += 1\n"
            "    return cnt\n"
        ),
    },
    {
        "id": "M10",
        "lang": "cpp",
        "desc": "C++ I/O lento (cout + endl sem sync_with_stdio(false))",
        "code": (
            "#include <iostream>\n"
            "int main() {\n"
            "    long long s = 0;\n"
            "    for (int i = 1; i <= 30000; ++i) {\n"
            "        s += i;\n"
            "        if (i % 500 == 0) std::cout << s << std::endl;\n"
            "    }\n"
            "    std::cout << s << std::endl;\n"
            "    return 0;\n"
            "}\n"
        ),
    },
    {
        "id": "M11",
        "lang": "cpp",
        "desc": "C++ Contagem de primos até 35000 (trial div -> Crivo)",
        "code": (
            "#include <iostream>\n"
            "int main() {\n"
            "    volatile int limit = 35000;\n"
            "    int count = 0;\n"
            "    for (int n = 2; n < limit; ++n) {\n"
            "        bool ok = true;\n"
            "        for (int d = 2; d * d <= n; ++d) {\n"
            "            if (n % d == 0) { ok = false; break; }\n"
            "        }\n"
            "        if (ok) ++count;\n"
            "    }\n"
            "    std::cout << count << \"\\n\";\n"
            "    return 0;\n"
            "}\n"
        ),
    },
    {
        "id": "M12",
        "lang": "cpp",
        "desc": "C++ Arquivo extenso (>7000 chars) com boilerplate + main()",
        "code": (
            "#include <iostream>\n"
            "// " + ("BOILERPLATE_COMPETITIVO_BLAZINGIO_HEADER " * 165) + "\n"
            "static inline int helper_id(int x) { return x; }\n"
            "int main() {\n"
            "    volatile int limit = 30000;\n"
            "    int count = 0;\n"
            "    for (int n = 2; n < limit; ++n) {\n"
            "        bool ok = true;\n"
            "        for (int d = 2; d * d <= n; ++d) {\n"
            "            if (n % d == 0) { ok = false; break; }\n"
            "        }\n"
            "        if (ok) ++count;\n"
            "    }\n"
            "    std::cout << helper_id(count) << \"\\n\";\n"
            "    return 0;\n"
            "}\n"
        ),
    },
]


def eval_raw_candidate(lang: str, base_code: str, cand_code: str,
                       py_verifier: DeterministicVerifier,
                       cpp_verifier: NativeSIMDVerifier) -> tuple[bool, float, str]:
    if not cand_code or not cand_code.strip():
        return False, 1.0, "vazio"
    if lang == "python":
        ev = py_verifier.evaluate(base_code, cand_code)
        ok = bool(ev.get("valid")) and float(ev.get("score") or 0.0) >= 1.15
        return ok, float(ev.get("score") or 1.0) if ok else 1.0, ev.get("log", "")[:55]
    else:
        ev = cpp_verifier.evaluate_native(base_code, cand_code, lang="cpp")
        sp = float(ev.get("speedup") or 0.0)
        ok = bool(ev.get("valid")) and sp >= 1.15
        return ok, sp if ok else 1.0, ev.get("log", "")[:55]


def main() -> int:
    m = ImmutableManifest("manifest.json")
    wd = SecurityWatchdog(m)
    py_v = DeterministicVerifier(m, wd)
    cc = r"F:\tools\gcc-16.2.0\mingw64\bin\g++.exe"
    cpp_v = NativeSIMDVerifier(max_exec_ms=2000, cc=cc, reps=5, cheap_pairs=2, min_ratio=1.15)

    scratch_ws = ROOT / "workspace" / "_bench_ab"
    scratch_skills = ROOT / ".scratch" / "bench_ab_skills"
    for d in (scratch_ws, scratch_skills):
        if d.exists():
            shutil.rmtree(d, ignore_errors=True)
        d.mkdir(parents=True, exist_ok=True)

    results = []
    print(f"=== BENCHMARK COMPARATIVO A/B ({len(MISSIONS)} MISSÕES) | LLM: Qwen3-0.6B (:8088) ===\n")
    print(f"{'ID':<4} {'Lang':<6} {'Chars':>6} | {'SEM PROJETO (LLM Puro)':<26} | {'COM NOSSO PROJETO (ForgeCore+AM)':<34}")
    print("-" * 92)

    try:
        for mis in MISSIONS:
            mid = mis["id"]
            lang = mis["lang"]
            code = mis["code"]

            # --- BRAÇO A: SEM NOSSO PROJETO ---
            t0 = time.perf_counter()
            raw_cand, raw_toks = call_raw_llm(code, lang)
            raw_ok, raw_score, raw_log = eval_raw_candidate(lang, code, raw_cand, py_v, cpp_v)
            raw_dt = time.perf_counter() - t0

            # --- BRAÇO B: COM NOSSO PROJETO ---
            ext = ".cpp" if lang == "cpp" else ".py"
            target_path = scratch_ws / f"{mid}{ext}"
            target_path.write_text(code, encoding="utf-8")

            eng = ForgeCoreOrchestrator("manifest.json")
            eng.scanner = FastScannerAndSkillRunner(skills_dir=str(scratch_skills), watchdog=eng.watchdog)
            eng.distiller.skills_dir = str(scratch_skills)
            proposer = UniversalProposerAgent(eng.manifest, base_url="http://127.0.0.1:8088/v1")
            eng.set_proposer(proposer)

            t1 = time.perf_counter()
            if lang == "python":
                res = eng.process_target(str(target_path), max_rounds=2)
            else:
                res = eng.optimize_native_module(str(target_path), lang="cpp", max_rounds=2)
            proj_dt = time.perf_counter() - t1

            proj_stage = int(res.get("stage", 0) or 0)
            proj_score = float(res.get("score") or 1.0)
            proj_ok = (proj_stage > 0) and (proj_score >= 1.15)
            if not proj_ok:
                proj_score = 1.0
            proj_toks = int(proposer.stats.get("tokens_used", 0) or proposer.tokens_used or 0)
            proj_skill = str(res.get("skill") or "")

            a_str = f"{'PASS' if raw_ok else 'FAIL'} {raw_score:6.2f}x ({raw_toks:4d} tok)"
            b_tag = proj_skill if proj_skill else f"st{proj_stage}"
            b_str = f"{'PASS' if proj_ok else 'FAIL'} {proj_score:6.2f}x ({proj_toks:4d} tok, {b_tag})"
            print(f"{mid:<4} {lang:<6} {len(code):>6} | {a_str:<26} | {b_str:<34}")

            results.append({
                "id": mid,
                "lang": lang,
                "desc": mis["desc"],
                "chars": len(code),
                "raw_ok": raw_ok,
                "raw_score": raw_score,
                "raw_toks": raw_toks,
                "raw_dt": raw_dt,
                "proj_ok": proj_ok,
                "proj_score": proj_score,
                "proj_stage": proj_stage,
                "proj_skill": proj_skill,
                "proj_toks": proj_toks,
                "proj_dt": proj_dt,
            })
    finally:
        shutil.rmtree(scratch_ws, ignore_errors=True)
        shutil.rmtree(scratch_skills, ignore_errors=True)

    # =================================================================
    # CÁLCULO DOS ÍNDICES EM PORCENTAGEM (%)
    # =================================================================
    n = len(results)
    raw_wins = sum(1 for r in results if r["raw_ok"])
    proj_wins = sum(1 for r in results if r["proj_ok"])

    raw_rate = (raw_wins / n) * 100.0
    proj_rate = (proj_wins / n) * 100.0
    pp_gain = proj_rate - raw_rate
    rel_gain = ((proj_rate - raw_rate) / raw_rate * 100.0) if raw_rate > 0 else float("inf")

    # Redução média percentual de latência: (1 - 1/speedup) * 100%
    raw_lat_red = sum((1.0 - 1.0 / r["raw_score"]) * 100.0 for r in results) / n
    proj_lat_red = sum((1.0 - 1.0 / r["proj_score"]) * 100.0 for r in results) / n

    # Speedup geométrico médio
    raw_geomean = math.exp(sum(math.log(max(1.0, r["raw_score"])) for r in results) / n)
    proj_geomean = math.exp(sum(math.log(max(1.0, r["proj_score"])) for r in results) / n)
    speedup_pct_gain = ((proj_geomean - raw_geomean) / raw_geomean) * 100.0

    # Zero-token resolutions
    zero_tok_wins = sum(1 for r in results if r["proj_ok"] and r["proj_toks"] == 0)
    zero_tok_pct = (zero_tok_wins / n) * 100.0

    print("\n" + "=" * 92)
    print("RESUMO EMPÍRICO EM ÍNDICE DE PORCENTAGEM (%):")
    print(f"  Missões Avaliadas                     : {n}")
    print(f"  Taxa de Otimização Válida (SEM)       : {raw_wins}/{n} ({raw_rate:.1f}%)")
    print(f"  Taxa de Otimização Válida (COM)       : {proj_wins}/{n} ({proj_rate:.1f}%)")
    print(f"  Ganho Absoluto em Pontos Percentuais  : +{pp_gain:.1f} pp")
    if math.isfinite(rel_gain):
        print(f"  Ganho Relativo na Taxa de Sucesso     : +{rel_gain:.1f}%")
    print(f"  Redução Média de Latência (SEM)       : {raw_lat_red:.1f}%")
    print(f"  Redução Média de Latência (COM)       : {proj_lat_red:.1f}% (+{proj_lat_red - raw_lat_red:.1f} pp)")
    print(f"  Speedup Geométrico Médio (SEM -> COM) : {raw_geomean:.2f}x -> {proj_geomean:.2f}x (+{speedup_pct_gain:.1f}%)")
    print(f"  Missões Resolvidas com 0 Tokens (COM) : {zero_tok_wins}/{n} ({zero_tok_pct:.1f}%)")
    print("=" * 92)

    out_json = ROOT / ".scratch" / globals().get("OUT_NAME", "stress_ab_12_results.json")
    out_json.parent.mkdir(parents=True, exist_ok=True)
    out_json.write_text(json.dumps({
        "n": n,
        "raw_wins": raw_wins,
        "proj_wins": proj_wins,
        "raw_rate_pct": round(raw_rate, 2),
        "proj_rate_pct": round(proj_rate, 2),
        "pp_gain": round(pp_gain, 2),
        "raw_lat_reduction_pct": round(raw_lat_red, 2),
        "proj_lat_reduction_pct": round(proj_lat_red, 2),
        "raw_geomean": round(raw_geomean, 4),
        "proj_geomean": round(proj_geomean, 4),
        "speedup_pct_gain": round(speedup_pct_gain, 2),
        "zero_tok_pct": round(zero_tok_pct, 2),
        "missions": results,
    }, indent=2, ensure_ascii=False), encoding="utf-8")
    return 0


if __name__ == "__main__":
    sys.exit(main())
