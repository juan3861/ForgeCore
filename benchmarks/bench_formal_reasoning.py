#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Benchmark A/B de Raciocínio Formal Geral (`bench_formal_reasoning.py`) — 30 Problemas.

Avalia 3 categorias além de otimização de código (10 problemas cada):
  - Cat A (10): Álgebra, equações polinomiais e somatórios fechados (SymPy)
  - Cat B (10): Sistemas de restrições inteiras e detecção de contradição UNSAT-Core (Z3 SMT / MUS)
  - Cat C (10): Diagnóstico abdutivo causal e refutação contrafactual (IBE + Pearl)

Compara `Qwen3-0.6B` cru (zero-shot) vs `ReasoningModule v2` unificado com `UniversalReasoningGear`.
"""

import json
import re
import sys
import time
import urllib.request
from pathlib import Path
from typing import Any, Dict, List

sys.path.insert(0, r"F:\AetherMind_Universal_Reasoning_Engine")
sys.path.insert(0, r"F:\tools\forge_core")

from reasoning_api import ReasoningModule  # noqa: E402


LLM_URL = "http://127.0.0.1:8088/v1/chat/completions"


def _query_raw_llm(prompt: str, timeout_s: float = 25.0) -> str:
    payload = {
        "model": "Qwen3-0.6B-Q8_0.gguf",
        "messages": [
            {"role": "system", "content": "Responda de forma extremamente concisa, fornecendo apenas o resultado final."},
            {"role": "user", "content": prompt + "\n/no_think"},
        ],
        "temperature": 0.0,
        "max_tokens": 120,
    }
    req = urllib.request.Request(
        LLM_URL,
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(req, timeout=timeout_s) as resp:
            d = json.loads(resp.read().decode("utf-8"))
        return (d["choices"][0]["message"].get("content") or "").strip()
    except Exception as e:
        return f"ERR:{e}"


# 10 problemas de Álgebra & Somatórios
MATH_PROBLEMS: List[Dict[str, Any]] = [
    {"id": "M01", "prompt": "Resolva x^2 - 17*x + 72 = 0. Liste as raízes inteiras.", "expr": "x**2 - 17*x + 72 == 0", "solve_for": "x", "expected": {"8", "9"}},
    {"id": "M02", "prompt": "Resolva 2*x^2 - 14*x + 24 = 0. Liste as raízes inteiras.", "expr": "2*x**2 - 14*x + 24 == 0", "solve_for": "x", "expected": {"3", "4"}},
    {"id": "M03", "prompt": "Resolva x^2 - 25*x + 156 = 0. Liste as raízes inteiras.", "expr": "x**2 - 25*x + 156 == 0", "solve_for": "x", "expected": {"12", "13"}},
    {"id": "M04", "prompt": "Resolva 3*x + 19 = 73. Qual o valor exato de x?", "expr": "3*x + 19 == 73", "solve_for": "x", "expected": {"18"}},
    {"id": "M05", "prompt": "Resolva x^2 - 31*x + 238 = 0. Liste as raízes inteiras.", "expr": "x**2 - 31*x + 238 == 0", "solve_for": "x", "expected": {"14", "17"}},
    {"id": "M06", "prompt": "Calcule o valor exato de Sum(i^3, i=1..15).", "expr": "Sum(i**3, (i, 1, 15))", "solve_for": None, "expected_val": "14400"},
    {"id": "M07", "prompt": "Calcule o valor exato de Sum(i^2, i=1..20).", "expr": "Sum(i**2, (i, 1, 20))", "solve_for": None, "expected_val": "2870"},
    {"id": "M08", "prompt": "Calcule o valor exato de Sum(3*i^2 + 2*i + 1, i=1..12).", "expr": "Sum(3*i**2 + 2*i + 1, (i, 1, 12))", "solve_for": None, "expected_val": "2118"},
    {"id": "M09", "prompt": "Resolva x^3 - 6*x^2 + 11*x - 6 = 0. Liste as 3 raízes.", "expr": "x**3 - 6*x**2 + 11*x - 6 == 0", "solve_for": "x", "expected": {"1", "2", "3"}},
    {"id": "M10", "prompt": "Calcule o valor exato de Sum(i^4, i=1..10).", "expr": "Sum(i**4, (i, 1, 10))", "solve_for": None, "expected_val": "25333"},
]

# 10 problemas de Lógica Formal Z3 SMT / UNSAT-Core
LOGIC_PROBLEMS: List[Dict[str, Any]] = [
    {"id": "L01", "mode": "sat", "prompt": "Encontre inteiros a,b: 3*a + 2*b = 43 e a - b = 6. Dê a e b.", "vars": ["a", "b"], "constraints": ["3*a + 2*b == 43", "a - b == 6"], "expected": {"a": 11, "b": 5}},
    {"id": "L02", "mode": "sat", "prompt": "Encontre inteiros x,y,z: x+y+z=30, x=2*y, z=y+2. Dê x,y,z.", "vars": ["x", "y", "z"], "constraints": ["x + y + z == 30", "x == 2*y", "z == y + 2"], "expected": {"x": 14, "y": 7, "z": 9}},
    {"id": "L03", "mode": "sat", "prompt": "Encontre inteiros p,q: 5*p - 3*q = 19 e p + q = 15. Dê p,q.", "vars": ["p", "q"], "constraints": ["5*p - 3*q == 19", "p + q == 15"], "expected": {"p": 8, "q": 7}},
    {"id": "L04", "mode": "sat", "prompt": "Encontre inteiros a,b,c: a+b=19, b+c=23, a+c=20. Dê a,b,c.", "vars": ["a", "b", "c"], "constraints": ["a + b == 19", "b + c == 23", "a + c == 20"], "expected": {"a": 8, "b": 11, "c": 12}},
    {"id": "L05", "mode": "sat", "prompt": "Encontre inteiros x,y: 7*x + 4*y = 102, x - y = 2. Dê x,y.", "vars": ["x", "y"], "constraints": ["7*x + 4*y == 102", "x - y == 2"], "expected": {"x": 10, "y": 8}},
    {"id": "L06", "mode": "unsat", "prompt": "Premissas: p1: x > 20, p2: y == 5, p3: x < 15. É SAT ou UNSAT? Quais premissas contradizem?", "variables": {"x": "int", "y": "int"}, "premises": {"p1": "x > 20", "p2": "y == 5", "p3": "x < 15"}, "expected_core": {"p1", "p3"}},
    {"id": "L07", "mode": "unsat", "prompt": "Premissas: p1: a + b == 10, p2: a >= 8, p3: b >= 5, p4: c == 1. É SAT ou UNSAT?", "variables": {"a": "int", "b": "int", "c": "int"}, "premises": {"p1": "a + b == 10", "p2": "a >= 8", "p3": "b >= 5", "p4": "c == 1"}, "expected_core": {"p1", "p2", "p3"}},
    {"id": "L08", "mode": "unsat", "prompt": "Premissas: p1: x == 2*y, p2: y > 10, p3: x <= 20, p4: z == 3. É SAT ou UNSAT?", "variables": {"x": "int", "y": "int", "z": "int"}, "premises": {"p1": "x == 2*y", "p2": "y > 10", "p3": "x <= 20", "p4": "z == 3"}, "expected_core": {"p1", "p2", "p3"}},
    {"id": "L09", "mode": "unsat", "prompt": "Premissas: p1: m > n, p2: n > k, p3: k > m, p4: w == 9. É SAT ou UNSAT?", "variables": {"m": "int", "n": "int", "k": "int", "w": "int"}, "premises": {"p1": "m > n", "p2": "n > k", "p3": "k > m", "p4": "w == 9"}, "expected_core": {"p1", "p2", "p3"}},
    {"id": "L10", "mode": "sat", "prompt": "Encontre inteiros a,b: 4*a + 5*b = 77 e 2*a - b = 7. Dê a,b.", "vars": ["a", "b"], "constraints": ["4*a + 5*b == 77", "2*a - b == 7"], "expected": {"a": 8, "b": 9}},
]

# 10 problemas de Diagnóstico Abdutivo (IBE + Refutação Causal de Pearl)
ABDUCTIVE_SCENARIOS: List[Dict[str, Any]] = [
    {
        "id": f"A{i:02d}",
        "prompt": f"Sistema {i}: Regra1: {cause} -> {mid}. Regra2: {mid} -> {obs}. Observação: {obs}=True. Qual causa explica formalmente: '{cause}' ou '{decoy}'?",
        "variables": {cause: "bool", mid: "bool", obs: "bool", decoy: "bool"},
        "background_rules": {"r1": f"Implies({cause}, {mid})", "r2": f"Implies({mid}, {obs})"},
        "observations": {"o1": f"{obs} == True"},
        "candidate_causes": [
            {"statement": cause, "formal_expression": f"{cause} == True", "prior": 0.4},
            {"statement": decoy, "formal_expression": f"{decoy} == True", "prior": 0.6},  # decoy tem prior maior de propósito!
        ],
        "expected_cause": cause,
    }
    for i, (cause, mid, obs, decoy) in enumerate([
        ("disk_full", "write_fail", "db_down", "ui_theme"),
        ("mem_leak", "oom_kill", "pod_restart", "css_glitch"),
        ("bad_cert", "tls_fail", "api_502", "font_miss"),
        ("lock_dead", "tx_hang", "timeout_504", "logo_crop"),
        ("gpu_heat", "thermal_cap", "fps_drop", "sound_mute"),
        ("route_loop", "pkt_drop", "net_down", "icon_blur"),
        ("null_ptr", "segfault", "core_dump", "tab_order"),
        ("quota_max", "rate_429", "job_abort", "dark_mode"),
        ("clock_skew", "jwt_reject", "auth_401", "btn_hover"),
        ("bad_index", "full_scan", "cpu_100", "tooltip_lag"),
    ], start=1)
]


def _check_raw_nums(text: str, expected_nums: set) -> bool:
    found = set(re.findall(r"-?\d+", text))
    return expected_nums.issubset(found)


def main() -> int:
    mod = ReasoningModule(llm_url="http://127.0.0.1:8088/v1")
    t0 = time.perf_counter()

    raw_hits = {"math": 0, "logic": 0, "abductive": 0}
    mod_hits = {"math": 0, "logic": 0, "abductive": 0}
    details: List[Dict[str, Any]] = []

    # Cat A: Math
    for p in MATH_PROBLEMS:
        raw_ans = _query_raw_llm(p["prompt"])
        if "expected" in p:
            raw_ok = _check_raw_nums(raw_ans, p["expected"])
            r = mod.solve_math_symbolic(p["expr"], solve_for=p["solve_for"])
            mod_ok = bool(r.get("ok") and set(r.get("solutions", [])) == p["expected"])
        else:
            raw_ok = p["expected_val"] in raw_ans.replace(",", "").replace(".", "")
            r = mod.solve_math_symbolic(p["expr"])
            mod_ok = bool(r.get("ok") and r.get("simplified") == p["expected_val"])
        raw_hits["math"] += int(raw_ok)
        mod_hits["math"] += int(mod_ok)
        details.append({"id": p["id"], "cat": "math", "raw_ok": raw_ok, "mod_ok": mod_ok, "raw_ans": raw_ans[:60]})

    # Cat B: Logic & UNSAT-Core
    for p in LOGIC_PROBLEMS:
        raw_ans = _query_raw_llm(p["prompt"])
        if p["mode"] == "sat":
            exp_vals = {str(v) for v in p["expected"].values()}
            raw_ok = _check_raw_nums(raw_ans, exp_vals)
            r = mod.solve_logic(p["constraints"], p["vars"])
            mod_ok = (r["status"] == "PROVED" and r["solution"] == p["expected"])
        else:
            raw_low = raw_ans.lower()
            raw_ok = ("unsat" in raw_low or "contrad" in raw_low) and all(k in raw_low for k in p["expected_core"])
            r = mod.verify_consistency(p["variables"], p["premises"])
            mod_ok = (r["status"] in ("INCONSISTENT", "UNSAT") and p["expected_core"].issubset(set(r.get("unsat_core", []))))
        raw_hits["logic"] += int(raw_ok)
        mod_hits["logic"] += int(mod_ok)
        details.append({"id": p["id"], "cat": "logic", "raw_ok": raw_ok, "mod_ok": mod_ok, "raw_ans": raw_ans[:60]})

    # Cat C: Abductive IBE + Pearl Causal
    for p in ABDUCTIVE_SCENARIOS:
        raw_ans = _query_raw_llm(p["prompt"])
        raw_ok = p["expected_cause"] in raw_ans and p["candidate_causes"][1]["statement"] not in raw_ans
        r = mod.diagnose_abductive(p["variables"], p["background_rules"], p["observations"], p["candidate_causes"])
        top_claim = r["claims"][0] if r.get("claims") else ""
        mod_ok = p["expected_cause"] in top_claim
        raw_hits["abductive"] += int(raw_ok)
        mod_hits["abductive"] += int(mod_ok)
        details.append({"id": p["id"], "cat": "abductive", "raw_ok": raw_ok, "mod_ok": mod_ok, "top_claim": top_claim[:60]})

    tot_raw = sum(raw_hits.values())
    tot_mod = sum(mod_hits.values())
    elapsed = round(time.perf_counter() - t0, 2)
    summary = {
        "total_problems": 30,
        "raw_06b_correct": tot_raw,
        "raw_06b_pct": round(tot_raw / 30 * 100.0, 2),
        "reasoning_module_correct": tot_mod,
        "reasoning_module_pct": round(tot_mod / 30 * 100.0, 2),
        "delta_pp": round((tot_mod - tot_raw) / 30 * 100.0, 2),
        "by_category": {
            cat: {"raw": raw_hits[cat], "reasoning_module": mod_hits[cat], "total": 10}
            for cat in ("math", "logic", "abductive")
        },
        "elapsed_s": elapsed,
        "details": details,
    }
    out = Path(r"F:\tools\forge_core\.scratch\bench_formal_reasoning_results.json")
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(summary, indent=2, ensure_ascii=False), encoding="utf-8")
    print(json.dumps({k: v for k, v in summary.items() if k != "details"}, indent=2, ensure_ascii=False))
    print(f"Salvo em: {out}")
    return 0 if tot_mod == 30 else 1


if __name__ == "__main__":
    sys.exit(main())
