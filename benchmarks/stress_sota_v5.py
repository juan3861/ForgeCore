#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
AetherMind 2077 SOTA v5 Swarm Verification Battery (`stress_sota_v5.py`).

Comprehensive end-to-end empirical verification of ALL FIVE SOTA v5 frontiers
both standalone and through `ReasoningModule` + `reasoning_proxy_server.py`:
  1. Frontier 1 — `EvaluatorCascade` + multi-file `SEARCH/REPLACE` diff +
     `ASTNoveltyJudge` (<1ms) + `ParetoSpaceTimeSelector` (EffiBench-X Memory Integral)
  2. Frontier 2 — Live `:8088` `LiveLogprobEntropyDecoder` + `LEAPPrincipleExtractor`
     + `AdversarialCoevolutionProver` (`PVG`)
  3. Frontier 3 — `LLVMZ3Prover v2` C++ bounded loop unrolling + `z3.Array`
     GEP/load/store `PROVED` + `COUNTEREXAMPLE`
  4. Frontier 4 — `DPONeuralCritic` closed-loop inside `SymbolicPRM` +
     `PolyglotOptimizer v2` Pareto Space-Time (`JS`/`Go`/`Java`) + honest `ruby` runtime status
  5. Frontier 5 — Live `reasoning_proxy_server.py` HTTP OpenAI-compatible gateway
     (`/health`, `/v1/models`, `/v1/chat/completions`, `/v1/reason/*`)

Saves empirical proof artifact to:
  `F:\\tools\\forge_core\\.scratch\\stress_sota_v5_results.json`
"""

from __future__ import annotations

import json
import os
import sys
import threading
import time
import urllib.request
from pathlib import Path
from typing import Any, Dict

os.environ.setdefault("OPENBLAS_NUM_THREADS", "1")
os.environ.setdefault("OMP_NUM_THREADS", "1")

FORGECORE_ROOT = Path(r"F:\tools\forge_core")
URE_ROOT = Path(r"F:\AetherMind_Universal_Reasoning_Engine")

for p in (str(FORGECORE_ROOT), str(URE_ROOT)):
    if p not in sys.path:
        sys.path.insert(0, p)

from autonomous_loop import AccumulatedConstraintSynthesizer  # noqa: E402
from cognitive_decoding import (  # noqa: E402
    DEFAULT_TRAJECTORY_PATH,
    AdversarialCoevolutionProver,
    LEAPPrincipleExtractor,
    LiveLogprobEntropyDecoder,
)
from evolver_cascade import (  # noqa: E402
    ASTNoveltyJudge,
    DiffSearchReplaceEngine,
    EvaluatorCascade,
    ParetoRecord,
    ParetoSpaceTimeSelector,
)
from llvm_z3_prover import LLVMZ3Prover  # noqa: E402
from online_rl_distiller import DPONeuralCritic  # noqa: E402
from polyglot_engine import PolyglotOptimizer, PolyglotVerifier, resolve_polyglot_runtimes  # noqa: E402
from reasoning_api import ReasoningModule  # noqa: E402
from reasoning_proxy_server import create_proxy_server  # noqa: E402
from semantic_invariants import SemanticFlowAnalyzer  # noqa: E402
from symbolic_mcts import MAPElitesArchive, SymbolicPRM  # noqa: E402


def _local_http_json(
    url: str,
    method: str = "GET",
    payload: Dict[str, Any] | None = None,
    headers: Dict[str, str] | None = None,
    timeout: float = 45.0,
) -> tuple[int, Dict[str, Any]]:
    req_headers = {"Content-Type": "application/json"}
    if headers:
        req_headers.update(headers)
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    req = urllib.request.Request(url, data=data, headers=req_headers, method=method)
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    with opener.open(req, timeout=timeout) as resp:
        raw = resp.read().decode("utf-8")
        return resp.status, json.loads(raw)


def verify_frontier_1_cascade_diff_novelty_pareto(mod: ReasoningModule) -> Dict[str, Any]:
    print("\n[1/5] Verifying Frontier 1: EvaluatorCascade + SEARCH/REPLACE + ASTNovelty + Pareto Space-Time...")
    t0 = time.perf_counter()

    # A. Multi-file SEARCH/REPLACE atomic apply + rollback
    files_init = {
        "math_ops.py": (
            "def sum_sq(n):\n"
            "    total = 0\n"
            "    for i in range(n):\n"
            "        total += i * i\n"
            "    return total\n"
        ),
        "runner.py": (
            "def run_benchmark():\n"
            "    acc = 0\n"
            "    for k in range(100):\n"
            "        acc += k\n"
            "    return acc\n"
        ),
    }
    good_diff = (
        "### FILE: math_ops.py\n"
        "<<<<<<< SEARCH\n"
        "  total = 0   \n"
        "  for i in range(n):\n"
        "      total += i * i\n"
        "  return total\n"
        "=======\n"
        "  return (n - 1) * n * (2 * n - 1) // 6\n"
        ">>>>>>> REPLACE\n"
        "### FILE: runner.py\n"
        "<<<<<<< SEARCH\n"
        "    acc = 0\n"
        "    for k in range(100):\n"
        "        acc += k\n"
        "    return acc\n"
        "=======\n"
        "    return 100 * 99 // 2\n"
        ">>>>>>> REPLACE\n"
    )
    bad_diff = (
        "### FILE: math_ops.py\n"
        "<<<<<<< SEARCH\n"
        "    return (n - 1) * n * (2 * n - 1) // 6\n"
        "=======\n"
        "    return (((\n"
        ">>>>>>> REPLACE\n"
    )

    diff_res = DiffSearchReplaceEngine.apply_diff(files_init, good_diff, lang="python")
    assert diff_res.ok and diff_res.applied_hunks == 2 and not diff_res.rolled_back, diff_res
    assert "return 100 * 99 // 2" in diff_res.files["runner.py"]

    rb_res = DiffSearchReplaceEngine.apply_diff(diff_res.files, bad_diff, lang="python")
    assert (not rb_res.ok) and rb_res.rolled_back, rb_res
    assert rb_res.files["math_ops.py"] == diff_res.files["math_ops.py"]

    api_diff = mod.apply_search_replace_evolve(files_init, good_diff, lang="python", check_novelty=True)
    assert api_diff["ok"] and api_diff["applied_hunks"] == 2 and api_diff["novelty"]["is_novel"], api_diff

    # B. ASTNoveltyJudge (<1ms clone rejection)
    base_code = (
        "def run_benchmark():\n"
        "    total = 0\n"
        "    for i in range(250000):\n"
        "        total += i * i\n"
        "    return total\n"
    )
    clone_code = (
        "def run_benchmark():\n"
        "    # renamed variable + comment clone\n"
        "    acc_val = 0\n"
        "    for idx in range(250000):\n"
        "        acc_val += idx * idx\n"
        "    return acc_val\n"
    )
    buggy_code = (
        "def run_benchmark():\n"
        "    return 250000 * 250001 // 2\n"
    )
    winner_code = (
        "def run_benchmark():\n"
        "    n = 250000\n"
        "    return (n - 1) * n * (2 * n - 1) // 6\n"
    )

    judge = ASTNoveltyJudge()
    t_nov = time.perf_counter()
    is_nov_clone, dist_clone = judge.is_novel(clone_code, [base_code], lang="python", min_distance=0.08)
    nov_ms = (time.perf_counter() - t_nov) * 1000.0
    is_nov_win, dist_win = judge.is_novel(winner_code, [base_code], lang="python", min_distance=0.08)
    assert (not is_nov_clone) and dist_clone == 0.0, (is_nov_clone, dist_clone)
    assert is_nov_win and dist_win > 0.08, (is_nov_win, dist_win)

    # C. ParetoSpaceTimeSelector
    pareto_inputs = [
        ParetoRecord("fast_ram_heavy", wall_ms=1.0, peak_rss_kb=90000.0, cpu_cycles=1000000, speedup=20.0),
        ParetoRecord("balanced_winner", wall_ms=1.8, peak_rss_kb=20000.0, cpu_cycles=1800000, speedup=15.0),
        ParetoRecord("dominated_slow", wall_ms=3.0, peak_rss_kb=30000.0, cpu_cycles=3000000, speedup=8.0),
    ]
    frontier = ParetoSpaceTimeSelector.compute_pareto_frontier(pareto_inputs)
    best_p = ParetoSpaceTimeSelector.select_best(pareto_inputs)
    assert {r.candidate_id for r in frontier} == {"fast_ram_heavy", "balanced_winner"}, frontier
    assert best_p is not None and best_p.candidate_id == "balanced_winner", best_p

    # D. 3-Stage EvaluatorCascade pruning at Stage 0 & Stage 1 and certifying winner at Stage 2
    cascade = EvaluatorCascade(novelty_min_distance=0.08, hw_reps=1, bench_reps=2)
    batch = cascade.evaluate_batch(
        baseline_code=base_code,
        candidates=[
            ("clone_mutant", clone_code),
            ("buggy_mutant", buggy_code),
            ("closed_form_winner", winner_code),
        ],
    )
    assert batch["pruned_at_stage"][0] >= 1, batch["pruned_at_stage"]
    assert batch["pruned_at_stage"][1] >= 1, batch["pruned_at_stage"]
    assert batch["best_candidate"] is not None and batch["best_candidate"].candidate_id == "closed_form_winner", batch
    assert batch["best_candidate"].speedup > 10.0 and batch["best_candidate"].space_time_integral > 0.0

    elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 2)
    print(
        f"  [PASS] Frontier 1: multi-file diff hunks={diff_res.applied_hunks}, rollback={rb_res.rolled_back}, "
        f"clone_check={nov_ms:.3f}ms, pruned={batch['pruned_at_stage']}, "
        f"winner={batch['best_candidate'].candidate_id} ({batch['best_candidate'].speedup:.2f}x, "
        f"sti={batch['best_candidate'].space_time_integral:.2f}) ({elapsed_ms} ms)"
    )
    return {
        "diff_applied_hunks": diff_res.applied_hunks,
        "rollback_verified": rb_res.rolled_back,
        "api_diff_novelty": api_diff["novelty"],
        "clone_check_ms": round(nov_ms, 4),
        "clone_dist": dist_clone,
        "winner_dist": dist_win,
        "pareto_frontier_ids": [r.candidate_id for r in frontier],
        "pareto_best_id": best_p.candidate_id,
        "cascade_pruned": batch["pruned_at_stage"],
        "cascade_winner": batch["best_candidate"].candidate_id,
        "cascade_winner_speedup": batch["best_candidate"].speedup,
        "cascade_winner_sti": batch["best_candidate"].space_time_integral,
        "elapsed_ms": elapsed_ms,
    }


def verify_frontier_2_cognitive_leap_pvg(mod: ReasoningModule) -> Dict[str, Any]:
    print("\n[2/5] Verifying Frontier 2: Live :8088 Logprob Entropy + LEAP + PVG Adversarial Co-Evolution...")
    t0 = time.perf_counter()

    decoder = LiveLogprobEntropyDecoder(
        base_url="http://127.0.0.1:8088/v1/chat/completions",
        entropy_threshold=0.70,
        varentropy_threshold=0.25,
        best_of_k=3,
    )
    det = decoder.decode("Repeat verbatim: alpha beta gamma delta", temperature=0.0, max_tokens=20)
    assert det.tokens_used > 0, det

    unc = decoder.decode("Guess a random 4-digit number and give a 10-word reason.", temperature=0.8, max_tokens=40)
    assert unc.tokens_used > 0 and (unc.high_varentropy_tokens > 0 or unc.resamples_triggered >= 1), unc

    api_dec = mod.decode_with_entropy("Reply with OK.", temperature=0.0, max_tokens=16)
    assert api_dec["tokens_used"] > 0 and "phase_quadrant" in api_dec, api_dec

    synth = AccumulatedConstraintSynthesizer()
    synth.record_counterexample({"n": 0}, source="Z3", detail="zero-edge divergence")
    leap = LEAPPrincipleExtractor(trajectory_path=DEFAULT_TRAJECTORY_PATH)
    leap_res = leap.extract_principles(lang="python", tags=["dp_overlapping_subproblems"], constraint_synthesizer=synth)
    assert leap_res.trajectories_harvested >= 1 and "<LEAP_PRINCIPLES>" in leap_res.principles_block, leap_res

    api_leap = mod.extract_leap_principles(lang="python", prompt="Optimize sum_sq(n)")
    assert "<LEAP_PRINCIPLES>" in api_leap["injected_prompt"], api_leap

    pvg_base = (
        "def count_even_up_to(n: int) -> int:\n"
        "    if n < 0:\n"
        "        return 0\n"
        "    total = 0\n"
        "    for i in range(0, n + 1):\n"
        "        if i % 2 == 0:\n"
        "            total += 1\n"
        "    return total\n"
    )
    pvg_buggy = (
        "def count_even_up_to(n: int) -> int:\n"
        "    if n <= 0:\n"
        "        return 0\n"
        "    return (n // 2) + 1\n"
    )
    pvg_equiv = (
        "def count_even_up_to(n: int) -> int:\n"
        "    if n < 0:\n"
        "        return 0\n"
        "    return (n // 2) + 1\n"
    )
    pvg = AdversarialCoevolutionProver()
    bug_res = pvg.prove_equivalence(pvg_base, pvg_buggy)
    ok_res = mod.run_adversarial_pvg(pvg_base, pvg_equiv)
    assert bug_res["passed"] is False and len(bug_res["adversarial_counterexamples"]) >= 1, bug_res
    assert ok_res["passed"] is True and ok_res["sneaky_mutants_caught"] >= 2 and ok_res["robustness_score"] > 0.6, ok_res

    elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 2)
    print(
        f"  [PASS] Frontier 2: det={det.phase_quadrant}(H={det.mean_entropy:.3f}), "
        f"unc={unc.phase_quadrant}(resamples={unc.resamples_triggered}, branches={unc.branches_evaluated}), "
        f"LEAP={leap_res.trajectories_harvested} trajs, "
        f"PVG_ok=True(mutants={ok_res['sneaky_mutants_caught']}, score={ok_res['robustness_score']}) ({elapsed_ms} ms)"
    )
    return {
        "backend_model": decoder.model,
        "det_quadrant": det.phase_quadrant,
        "det_mean_entropy": det.mean_entropy,
        "unc_quadrant": unc.phase_quadrant,
        "unc_resamples": unc.resamples_triggered,
        "unc_branches": unc.branches_evaluated,
        "leap_trajectories_harvested": leap_res.trajectories_harvested,
        "leap_low_level_count": len(leap_res.low_level_principles),
        "pvg_bug_caught": bug_res["adversarial_counterexamples"],
        "pvg_equiv": ok_res,
        "elapsed_ms": elapsed_ms,
    }


def verify_frontier_3_llvm_z3_v2(mod: ReasoningModule) -> Dict[str, Any]:
    print("\n[3/5] Verifying Frontier 3: LLVMZ3Prover v2 C++ Loop Unrolling + Symbolic z3.Array...")
    t0 = time.perf_counter()

    cpp_loop_base = (
        "int bounded_sum(int x) {\n"
        "    int acc = 0;\n"
        "    for (int i = 0; i < 7; ++i) {\n"
        "        acc += (x + i);\n"
        "    }\n"
        "    return acc;\n"
        "}\n"
    )
    cpp_loop_ok = "int bounded_sum(int x) { return 7 * x + 21; }\n"
    cpp_loop_bad = "int bounded_sum(int x) { return 7 * x + 20; }\n"

    prover = LLVMZ3Prover()
    r_loop_o1 = prover.prove_cpp_equivalence(cpp_loop_base, cpp_loop_ok, lang="cpp", max_unroll=16, opt_level="-O1")
    r_loop_o0 = prover.prove_cpp_equivalence(cpp_loop_base, cpp_loop_ok, lang="cpp", max_unroll=16, opt_level="-O0")
    r_loop_bad = mod.verify_equivalence(cpp_loop_base, cpp_loop_bad, lang="cpp")
    assert r_loop_o1["status"] == "PROVED", r_loop_o1
    assert r_loop_o0["status"] == "PROVED", r_loop_o0
    assert (not r_loop_bad["passed"]) and r_loop_bad["formal_status"] == "COUNTEREXAMPLE", r_loop_bad

    cpp_arr_base = (
        "int sum4(const int* a) {\n"
        "    int s = 0;\n"
        "    for (int i = 0; i < 4; ++i) {\n"
        "        s += a[i];\n"
        "    }\n"
        "    return s;\n"
        "}\n"
    )
    cpp_arr_ok = "int sum4(const int* a) { return a[0] + a[1] + a[2] + a[3]; }\n"
    cpp_arr_bad = "int sum4(const int* a) { return a[0] + a[1] + a[2] + a[2]; }\n"

    r_arr_ok = mod.verify_equivalence(cpp_arr_base, cpp_arr_ok, lang="cpp")
    r_arr_bad = mod.verify_equivalence(cpp_arr_base, cpp_arr_bad, lang="cpp")
    assert r_arr_ok["passed"] and r_arr_ok["formal_status"] == "PROVED" and r_arr_ok.get("backend") == "llvm_z3_bitvec", r_arr_ok
    assert (not r_arr_bad["passed"]) and r_arr_bad["formal_status"] == "COUNTEREXAMPLE", r_arr_bad
    assert isinstance(r_arr_bad.get("counterexample"), dict) and "a" in r_arr_bad["counterexample"], r_arr_bad

    elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 2)
    print(
        f"  [PASS] Frontier 3: loop_O1={r_loop_o1['status']}, loop_O0={r_loop_o0['status']}, "
        f"loop_bad={r_loop_bad['counterexample']}, array_ok={r_arr_ok['formal_status']}, "
        f"array_bad={r_arr_bad['counterexample']} ({elapsed_ms} ms)"
    )
    return {
        "loop_o1_status": r_loop_o1["status"],
        "loop_o0_status": r_loop_o0["status"],
        "loop_bad_cex": r_loop_bad["counterexample"],
        "array_ok_status": r_arr_ok["formal_status"],
        "array_ok_func": r_arr_ok.get("func_name"),
        "array_bad_cex": r_arr_bad["counterexample"],
        "elapsed_ms": elapsed_ms,
    }


def verify_frontier_4_dpo_critic_and_polyglot_v2(mod: ReasoningModule) -> Dict[str, Any]:
    print("\n[4/5] Verifying Frontier 4: DPONeuralCritic in SymbolicPRM + Polyglot v2 (JS/Go/Java/Ruby)...")
    t0 = time.perf_counter()

    # A. DPONeuralCritic closed-loop inside SymbolicPRM & MAPElitesArchive clone dedup
    base_py = "def run_benchmark():\n    s = 0\n    for i in range(1, 50000):\n        s += i\n    return s\n"
    fast_py = "def run_benchmark():\n    return 49999 * 50000 // 2\n# PROVED Z3\n"
    clone_py = "def run_benchmark():\n    # clone with comment\n    return 49999 * 50000 // 2\n"
    slow_py = "def run_benchmark():\n    return sum(i for i in range(1, 50000))\n"

    contract = SemanticFlowAnalyzer.build_contract(base_py, lang="python")
    v_fast = SymbolicPRM.score_step(base_py, fast_py, contract, lang="python", run_formal=True, use_neural_critic=True)
    v_slow = SymbolicPRM.score_step(base_py, slow_py, contract, lang="python", run_formal=True, use_neural_critic=True)
    assert v_fast.passed and v_fast.neural_critic_delta != 0.0, v_fast
    assert (v_fast.score, v_fast.neural_critic_delta) > (v_slow.score, v_slow.neural_critic_delta), (v_fast, v_slow)

    archive = MAPElitesArchive(num_islands=2, deduplicate_clones=True)
    assert archive.add(fast_py, "closed_form", v_fast, island_id=0) is True
    assert archive.add(clone_py, "clone", v_fast, island_id=0) is False
    arch_stats = archive.summary_stats()
    assert arch_stats["clones_rejected"] >= 1, arch_stats

    api_critic = mod.score_with_dpo_critic(
        prompt="[python] Substituir loop O(N) por fórmula fechada O(1).",
        candidate_code=fast_py,
        base_code=base_py,
    )
    assert api_critic["score_delta"] > 0.0, api_critic

    # B. PolyglotOptimizer v2 Pareto Space-Time (JS/Go/Java) + honest Ruby runtime status
    js_slow = "let total = 0;\nfor (let i = 1; i < 80000000; i++) {\n    total += i;\n}\nconsole.log(total);\n"
    go_slow = "package main\nimport \"fmt\"\nfunc main() {\n    s := \"\"\n    for i := 0; i < 60000; i++ {\n        s += \"x\"\n    }\n    fmt.Println(len(s))\n}\n"
    java_slow = "public class PolyBenchV5 {\n    public static void main(String[] args) {\n        String s = \"\";\n        for (int i = 0; i < 45000; i++) {\n            s += \"a\";\n        }\n        System.out.println(s.length());\n    }\n}\n"
    ruby_slow = "total = 0\n(0...100000).each { |i| total += i }\nputs total\n"

    pg = PolyglotOptimizer(verifier=PolyglotVerifier(reps=2, cheap_pairs=2, min_ratio=1.15), min_speedup=1.15)
    r_js = pg.optimize(js_slow, lang="js", use_llm=False)
    r_go = pg.optimize(go_slow, lang="go", use_llm=False)
    r_java = pg.optimize(java_slow, lang="java", use_llm=False)
    r_ruby = mod.optimize(ruby_slow, lang="ruby")

    assert r_js["ok"] and r_js["space_time_integral"] > 0.0, r_js
    assert r_go["ok"] and r_go["space_time_integral"] > 0.0 and (r_go["speedup"] > 2.0 or r_go["cycle_speedup"] > 2.0), r_go
    assert r_java["ok"] and r_java["space_time_integral"] > 0.0 and (r_java["speedup"] > 1.5 or r_java["cycle_speedup"] > 1.5), r_java

    runtimes = resolve_polyglot_runtimes()
    if not runtimes.get("ruby"):
        assert r_ruby["ok"] is False and r_ruby["stage"] == "runtime_missing", r_ruby
        assert r_ruby["detail"] == "ruby binary not found", r_ruby

    elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 2)
    print(
        f"  [PASS] Frontier 4: PRM_delta={v_fast.neural_critic_delta:+.4f}, clones_rejected={arch_stats['clones_rejected']}, "
        f"JS_sti={r_js['space_time_integral']}, Go_sti={r_go['space_time_integral']}, "
        f"Java_sti={r_java['space_time_integral']}, Ruby={r_ruby.get('stage')} ({elapsed_ms} ms)"
    )
    return {
        "prm_fast": {"score": v_fast.score, "neural_critic_delta": v_fast.neural_critic_delta},
        "prm_slow": {"score": v_slow.score, "neural_critic_delta": v_slow.neural_critic_delta},
        "archive_stats": arch_stats,
        "api_critic": api_critic,
        "polyglot": {
            "js": {"strategy": r_js["strategy"], "speedup": r_js["speedup"], "cycle_speedup": r_js["cycle_speedup"], "sti": r_js["space_time_integral"]},
            "go": {"strategy": r_go["strategy"], "speedup": r_go["speedup"], "cycle_speedup": r_go["cycle_speedup"], "sti": r_go["space_time_integral"]},
            "java": {"strategy": r_java["strategy"], "speedup": r_java["speedup"], "cycle_speedup": r_java["cycle_speedup"], "sti": r_java["space_time_integral"]},
            "ruby": {"ok": r_ruby["ok"], "stage": r_ruby.get("stage"), "detail": r_ruby.get("detail")},
        },
        "elapsed_ms": elapsed_ms,
    }


def verify_frontier_5_openai_proxy_gateway() -> Dict[str, Any]:
    print("\n[5/5] Verifying Frontier 5: Live OpenAI-Compatible Proxy Gateway (`reasoning_proxy_server.py`)...")
    t0 = time.perf_counter()

    server = create_proxy_server(host="127.0.0.1", port=0, backend_url="http://127.0.0.1:8088/v1", quiet=True)
    port = server.server_address[1]
    base = f"http://127.0.0.1:{port}"
    th = threading.Thread(target=server.serve_forever, daemon=True)
    th.start()
    try:
        st_h, health = _local_http_json(f"{base}/health", method="GET")
        assert st_h == 200 and health["ok"] is True and health["service"] == "aethermind-reasoning-proxy-v5", health
        assert health["backend_reachable"] is True, health

        st_m, models = _local_http_json(f"{base}/v1/models", method="GET")
        assert st_m == 200 and models["object"] == "list", models
        mids = [m["id"] for m in models["data"]]
        for req_m in ("aethermind-reasoning-v5", "auto", "entropy_decoding", "leap", "mcts", "autonomy"):
            assert req_m in mids, mids

        # Chat completions via model prefix (`entropy_decoding-Qwen3`)
        st_c1, c1 = _local_http_json(
            f"{base}/v1/chat/completions",
            method="POST",
            payload={
                "model": "entropy_decoding-Qwen3",
                "messages": [{"role": "user", "content": "Repeat verbatim: 12345"}],
                "temperature": 0.0,
                "max_tokens": 20,
            },
        )
        assert st_c1 == 200 and c1["choices"] and c1["aethermind_meta"]["reasoning_mode"] == "entropy_decoding", c1
        assert "entropy_trace" in c1["aethermind_meta"], c1

        # Chat completions via `X-Reasoning-Mode: leap` header
        st_c2, c2 = _local_http_json(
            f"{base}/v1/chat/completions",
            method="POST",
            headers={"X-Reasoning-Mode": "leap"},
            payload={
                "model": "aethermind-reasoning-v5",
                "messages": [{"role": "user", "content": "Write a fast Python sum_sq(n) function."}],
                "temperature": 0.1,
                "max_tokens": 32,
            },
        )
        assert st_c2 == 200 and c2["aethermind_meta"]["reasoning_mode"] == "leap", c2
        assert c2["aethermind_meta"]["leap_trace"]["trajectories_harvested"] >= 1, c2

        # Direct /v1/reason/verify
        st_v, ver = _local_http_json(
            f"{base}/v1/reason/verify",
            method="POST",
            payload={
                "lang": "cpp",
                "base_code": "int f(int x) { return (x > 5) ? (x * 4) : (x + 1); }",
                "cand_code": "int f(int x) { if (x > 5) return (x << 2); return x + 1; }",
            },
        )
        assert st_v == 200 and ver["passed"] is True and ver["formal_status"] == "PROVED", ver

        # Direct /v1/reason/optimize
        st_o, opt = _local_http_json(
            f"{base}/v1/reason/optimize",
            method="POST",
            payload={
                "lang": "python",
                "code": "def run_benchmark():\n    s = 0\n    for i in range(1, 50000):\n        s += i\n    return s\n",
            },
        )
        assert st_o == 200 and opt["ok"] is True and opt["speedup"] > 1.5, opt

        # Direct /v1/reason/epistemic
        st_e, epi = _local_http_json(
            f"{base}/v1/reason/epistemic",
            method="POST",
            payload={},
        )
        assert st_e == 200 and epi.get("status") == "PROVED" and "posterior_confidence" in epi and "spurious_confounder_audit" in epi, epi

        # Direct /v1/reason/dpo
        st_d, dpo = _local_http_json(
            f"{base}/v1/reason/dpo",
            method="POST",
            payload={
                "prompt": "[python] Substituir loop O(N) por fórmula fechada O(1).",
                "candidate_code": "def run_benchmark():\n    return 49999 * 50000 // 2\n# PROVED Z3",
                "base_code": "def run_benchmark():\n    s = 0\n    for i in range(1, 50000):\n        s += i\n    return s\n",
            },
        )
        assert st_d == 200 and dpo["score_delta"] > 0.0, dpo

        elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 2)
        print(
            f"  [PASS] Frontier 5: port={port}, models={len(mids)}, "
            f"chat_ent={c1['aethermind_meta']['entropy_trace']['phase_quadrant']}, "
            f"chat_leap_trajs={c2['aethermind_meta']['leap_trace']['trajectories_harvested']}, "
            f"verify={ver['formal_status']}, opt={opt['speedup']}x, dpo_delta={dpo['score_delta']} ({elapsed_ms} ms)"
        )
        return {
            "port": port,
            "health_service": health["service"],
            "models": mids,
            "chat_entropy_trace": c1["aethermind_meta"]["entropy_trace"],
            "chat_leap_trace": c2["aethermind_meta"]["leap_trace"],
            "reason_verify": {"passed": ver["passed"], "formal_status": ver["formal_status"], "backend": ver.get("backend")},
            "reason_optimize": {"ok": opt["ok"], "stage": opt["stage"], "speedup": opt["speedup"]},
            "reason_epistemic": {"status": epi["status"], "posterior_confidence": epi["posterior_confidence"], "spurious_audit": bool(epi["spurious_confounder_audit"])},
            "reason_dpo": dpo,
            "elapsed_ms": elapsed_ms,
        }
    finally:
        server.shutdown()
        server.server_close()
        th.join(timeout=5.0)


def main() -> int:
    print("=" * 78)
    print("AETHERMIND 2077 SOTA v5 EMPIRICAL VERIFICATION BATTERY")
    print("=" * 78)
    t_start = time.perf_counter()

    mod = ReasoningModule(llm_url="http://127.0.0.1:8088/v1")

    f1 = verify_frontier_1_cascade_diff_novelty_pareto(mod)
    f2 = verify_frontier_2_cognitive_leap_pvg(mod)
    f3 = verify_frontier_3_llvm_z3_v2(mod)
    f4 = verify_frontier_4_dpo_critic_and_polyglot_v2(mod)
    f5 = verify_frontier_5_openai_proxy_gateway()

    total_ms = round((time.perf_counter() - t_start) * 1000.0, 2)
    report = {
        "ok": True,
        "suite": "stress_sota_v5",
        "total_elapsed_ms": total_ms,
        "frontier_1_cascade_diff_novelty_pareto": f1,
        "frontier_2_cognitive_leap_pvg": f2,
        "frontier_3_llvm_z3_v2": f3,
        "frontier_4_dpo_critic_and_polyglot_v2": f4,
        "frontier_5_openai_proxy_gateway": f5,
    }

    out_path = FORGECORE_ROOT / ".scratch" / "stress_sota_v5_results.json"
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(report, indent=2, ensure_ascii=False), encoding="utf-8")

    print("\n" + "=" * 78)
    print(f"ALL 5 SOTA v5 FRONTIERS VERIFIED END-TO-END ({total_ms} ms)")
    print(f"Saved proof JSON -> {out_path}")
    print("=" * 78)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
