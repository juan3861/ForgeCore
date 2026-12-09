#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
AetherMind 2077 SOTA v4 Swarm Verification Battery (`stress_sota_v4.py`).

End-to-end empirical verification of ALL FOUR SOTA v4 frontiers both standalone
and through the unified `ReasoningModule` plug-in facade & CLI:
  1. Frontier 1 — Alive2-Style LLVM IR -> Z3 BitVec Equivalence + Honest Lean 4 Bridge:
     - `LLVMZ3Prover.prove_cpp_equivalence` (Clang 23.1.2 `-S -emit-llvm -O1` -> Z3 BitVec)
       proving `PROVED` equivalence, multi-block `phi` + `sdiv`, and `COUNTEREXAMPLE` witness
     - `ReasoningModule.verify_equivalence(..., lang="cpp")` wiring + CLI `verify-native`
     - `Lean4TheoremProver.formalize_conjecture` honest verification (`verified=False, backend="lean_binary_missing"`)
  2. Frontier 2 — Native C++ Live Win32 Hardware Telemetry + Polyglot JS/Go/Java Engine:
     - `RealtimeHardwareProfiler.compare_live_native` (`g++ -O3` + `-S` assembly + live Win32 handle counters)
     - `ReasoningModule.profile_realtime_hardware(..., lang="cpp")`
     - `PolyglotOptimizer` & `ReasoningModule.optimize(..., lang="js"|"go"|"java")` + CLI `polyglot`
  3. Frontier 3 — Online Contrastive Preference & Real PyTorch DPO Distillation:
     - `PreferencePairBuilder` harvesting real trajectories & EffiBench-X checkpoints -> JSONL
     - `PyTorchDPOCalibrator` AdamW gradient descent (`final_loss < initial_loss`, `margin` increasing, `.pt` saved)
     - `ReasoningModule.distill_preferences_dpo` + CLI `dpo-distill`
  4. Frontier 4 — Varentropy-Gated Adaptive Escalation (`ReasoningModule.optimize(..., auto_escalate=True)`):
     - `adaptive_ttc_budget` gating -> autonomous `NeuroSymbolicAutonomyLoop` convergence (`PROVED`)
       + `RealtimeHardwareProfiler` closed-loop hardware verification (`<REALTIME_HW_GRADIENT>`)

Saves empirical proof artifact to:
  `F:\\tools\\forge_core\\.scratch\\stress_sota_v4_results.json`
"""

import json
import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any, Dict

os.environ.setdefault("OPENBLAS_NUM_THREADS", "1")
os.environ.setdefault("OMP_NUM_THREADS", "1")

FORGECORE_ROOT = Path(r"F:\tools\forge_core")
URE_ROOT = Path(r"F:\AetherMind_Universal_Reasoning_Engine")

for p in (str(FORGECORE_ROOT), str(URE_ROOT)):
    if p not in sys.path:
        sys.path.insert(0, p)

from llvm_z3_prover import LLVMZ3Prover  # noqa: E402
from online_rl_distiller import (  # noqa: E402
    DEFAULT_JSONL_PATH,
    DEFAULT_SCRATCH_DIR,
    DEFAULT_WEIGHTS_PATH,
    PreferencePairBuilder,
    PyTorchDPOCalibrator,
)
from polyglot_engine import PolyglotOptimizer, PolyglotVerifier  # noqa: E402
from reasoning_api import ReasoningModule  # noqa: E402
from realtime_telemetry import HardwareBottleneckClassifier, RealtimeHardwareProfiler  # noqa: E402
from verifier.lean4_prover import Lean4TheoremProver  # noqa: E402


def verify_frontier_1_llvm_z3_and_lean4(mod: ReasoningModule) -> Dict[str, Any]:
    print("\n[1/5] Verifying Frontier 1: Clang LLVM IR -> Z3 BitVec + Honest Lean 4 Bridge...")
    t0 = time.perf_counter()

    cpp_base = (
        "int transform(int x) {\n"
        "    if (x > 10) return (x * 8) ^ 5;\n"
        "    return x + 1;\n"
        "}\n"
    )
    cpp_equiv = (
        "int transform(int x) {\n"
        "    return (x > 10) ? ((x << 3) ^ 5) : (x + 1);\n"
        "}\n"
    )
    cpp_buggy = (
        "int transform(int x) {\n"
        "    if (x > 10) return (x << 2) ^ 5;\n"
        "    return x + 1;\n"
        "}\n"
    )

    prover = LLVMZ3Prover()
    r_proved = prover.prove_cpp_equivalence(cpp_base, cpp_equiv, lang="cpp")
    assert r_proved["status"] == "PROVED", f"Expected PROVED, got {r_proved}"
    assert "define" in r_proved["base_ir"] and "define" in r_proved["cand_ir"]

    r_cex = prover.prove_cpp_equivalence(cpp_base, cpp_buggy, lang="cpp")
    assert r_cex["status"] == "COUNTEREXAMPLE", f"Expected COUNTEREXAMPLE, got {r_cex}"
    assert isinstance(r_cex["counterexample"], dict) and len(r_cex["counterexample"]) >= 1, r_cex

    # Through ReasoningModule.verify_equivalence(..., lang="cpp")
    api_proved = mod.verify_equivalence(cpp_base, cpp_equiv, lang="cpp")
    assert api_proved["passed"] is True and api_proved["formal_status"] == "PROVED", api_proved
    assert api_proved.get("backend") == "llvm_z3_bitvec", api_proved

    api_cex = mod.verify_equivalence(cpp_base, cpp_buggy, lang="cpp")
    assert api_cex["passed"] is False and api_cex["formal_status"] == "COUNTEREXAMPLE", api_cex
    assert isinstance(api_cex["counterexample"], dict) and len(api_cex["counterexample"]) >= 1, api_cex

    # Honest Lean 4 verification check (no fake verified=True without lean binary)
    lean = Lean4TheoremProver()
    lean_res = lean.formalize_conjecture(
        theorem_name="sota_v4_shift_equiv",
        premises=["x : Int", "x > 10"],
        conclusion="(x * 8) = (x * 8)",
        tactics=["rfl"],
    )
    assert lean_res["verified"] is False, f"Lean4 should not claim verified=True without binary: {lean_res}"
    assert lean_res["backend"] == "lean_binary_missing", lean_res
    assert lean_res["syntax_check_only"] is True, lean_res

    elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 2)
    print(
        f"  [PASS] LLVM-Z3 & Lean4: proved={api_proved['formal_status']} ({api_proved.get('func_name')}), "
        f"cex={api_cex['counterexample']}, lean4=(verified={lean_res['verified']}, backend={lean_res['backend']}) ({elapsed_ms} ms)"
    )
    return {
        "standalone_proved_status": r_proved["status"],
        "standalone_cex_status": r_cex["status"],
        "standalone_counterexample": r_cex["counterexample"],
        "api_proved": {
            "passed": api_proved["passed"],
            "formal_status": api_proved["formal_status"],
            "backend": api_proved.get("backend"),
            "func_name": api_proved.get("func_name"),
        },
        "api_cex": {
            "passed": api_cex["passed"],
            "formal_status": api_cex["formal_status"],
            "counterexample": api_cex["counterexample"],
        },
        "lean4_honesty": {
            "verified": lean_res["verified"],
            "backend": lean_res["backend"],
            "syntax_check_only": lean_res["syntax_check_only"],
        },
        "elapsed_ms": elapsed_ms,
    }


def verify_frontier_2_native_hw_and_polyglot(mod: ReasoningModule) -> Dict[str, Any]:
    print("\n[2/5] Verifying Frontier 2: Native C++ Live HW Telemetry + Polyglot (JS/Go/Java)...")
    t0 = time.perf_counter()

    cpp_alloc_base = (
        "#include <iostream>\n"
        "#include <vector>\n"
        "int main() {\n"
        "    const long long n = 8000000;\n"
        "    std::vector<long long> vals(n);\n"
        "    for (long long i = 0; i < n; ++i) vals[i] = i;\n"
        "    long long acc = 0;\n"
        "    for (long long i = 0; i < n; ++i) acc += vals[i];\n"
        "    std::cout << acc << \"\\n\";\n"
        "    return 0;\n"
        "}\n"
    )
    cpp_alu_cand = (
        "#include <iostream>\n"
        "int main() {\n"
        "    const long long n = 8000000;\n"
        "    long long acc = n * (n - 1) / 2;\n"
        "    std::cout << acc << \"\\n\";\n"
        "    return 0;\n"
        "}\n"
    )

    # A. Standalone RealtimeHardwareProfiler.compare_live_native
    nat_standalone = RealtimeHardwareProfiler.compare_live_native(
        cpp_alloc_base, cpp_alu_cand, lang="cpp", sample_interval_ms=1.5, timeout_s=20.0
    )
    assert nat_standalone["ok"] is True and nat_standalone["parity_ok"] is True, nat_standalone
    assert nat_standalone["cycle_speedup"] > 10.0, nat_standalone
    assert nat_standalone["page_fault_drop"] > 0, nat_standalone
    assert nat_standalone["cand_regime"] == HardwareBottleneckClassifier.CPU_ALU_COMPUTE_BOUND, nat_standalone
    assert "<REALTIME_HW_GRADIENT>" in nat_standalone["textgrad_feedback"]
    assert "<NATIVE_ASM_TELEMETRY>" in nat_standalone["textgrad_feedback"]

    # B. Via ReasoningModule.profile_realtime_hardware(..., lang="cpp")
    nat_api = mod.profile_realtime_hardware(
        code=cpp_alloc_base,
        cand_code=cpp_alu_cand,
        lang="cpp",
        sample_interval_ms=1.5,
        timeout_s=20.0,
    )
    assert nat_api["ok"] is True and nat_api["mode"] == "comparison" and nat_api["lang"] == "cpp", nat_api
    assert nat_api["cycle_speedup"] > 10.0, nat_api

    # C. Polyglot JS / Go / Java standalone + ReasoningModule.optimize
    js_slow = (
        "function solve() {\n"
        "    let total = 0;\n"
        "    for (let i = 1; i < 80000000; i++) {\n"
        "        total += i;\n"
        "    }\n"
        "    return total;\n"
        "}\n"
        "console.log(solve());\n"
    )
    go_str_slow = (
        "package main\n"
        "import \"fmt\"\n"
        "func main() {\n"
        "    s := \"\"\n"
        "    for i := 0; i < 60000; i++ {\n"
        "        s += \"x\"\n"
        "    }\n"
        "    fmt.Println(len(s))\n"
        "}\n"
    )
    java_str_slow = (
        "public class PolyBenchV4 {\n"
        "    public static void main(String[] args) {\n"
        "        String s = \"\";\n"
        "        for (int i = 0; i < 45000; i++) {\n"
        "            s += \"a\";\n"
        "        }\n"
        "        System.out.println(s.length());\n"
        "    }\n"
        "}\n"
    )

    pg_standalone = PolyglotOptimizer(
        verifier=PolyglotVerifier(reps=2, cheap_pairs=2, min_ratio=1.15), min_speedup=1.15
    )
    res_js_st = pg_standalone.optimize(js_slow, lang="js", use_llm=False)
    assert res_js_st["ok"] is True and res_js_st["tokens_used"] == 0, res_js_st

    res_js = mod.optimize(js_slow, lang="js")
    res_go = mod.optimize(go_str_slow, lang="go")
    res_java = mod.optimize(java_str_slow, lang="java")

    assert res_js["ok"] is True and res_js["tokens_used"] == 0, res_js
    assert res_go["ok"] is True and res_go["tokens_used"] == 0 and (res_go["cycle_speedup"] > 2.0 or res_go["speedup"] > 2.0), res_go
    assert res_java["ok"] is True and res_java["tokens_used"] == 0 and (res_java["cycle_speedup"] > 1.5 or res_java["speedup"] > 1.5), res_java

    elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 2)
    print(
        f"  [PASS] Native C++ HW: cycle_speedup={nat_api['cycle_speedup']:.2f}x, pf_drop={nat_api['page_fault_drop']}, "
        f"regimes={nat_api['base_regime']}->{nat_api['cand_regime']}"
    )
    print(
        f"  [PASS] Polyglot via ReasoningModule.optimize: "
        f"JS={res_js['speedup']}x/{res_js['cycle_speedup']}x ({res_js['strategy']}), "
        f"Go={res_go['speedup']}x/{res_go['cycle_speedup']}x ({res_go['strategy']}), "
        f"Java={res_java['speedup']}x/{res_java['cycle_speedup']}x ({res_java['strategy']}) ({elapsed_ms} ms)"
    )
    return {
        "native_cpp": {
            "cycle_speedup": nat_api["cycle_speedup"],
            "wall_speedup": nat_api["wall_speedup"],
            "rss_reduction_pct": nat_api["rss_reduction_pct"],
            "page_fault_drop": nat_api["page_fault_drop"],
            "base_regime": nat_api["base_regime"],
            "cand_regime": nat_api["cand_regime"],
            "base_asm_insns": nat_api["base_asm_metrics"].get("total_insns"),
            "cand_asm_insns": nat_api["cand_asm_metrics"].get("total_insns"),
        },
        "polyglot": {
            "js": {"stage": res_js["stage"], "strategy": res_js["strategy"], "speedup": res_js["speedup"], "cycle_speedup": res_js["cycle_speedup"], "tokens_used": res_js["tokens_used"]},
            "go": {"stage": res_go["stage"], "strategy": res_go["strategy"], "speedup": res_go["speedup"], "cycle_speedup": res_go["cycle_speedup"], "tokens_used": res_go["tokens_used"]},
            "java": {"stage": res_java["stage"], "strategy": res_java["strategy"], "speedup": res_java["speedup"], "cycle_speedup": res_java["cycle_speedup"], "tokens_used": res_java["tokens_used"]},
        },
        "elapsed_ms": elapsed_ms,
    }


def verify_frontier_3_online_dpo(mod: ReasoningModule) -> Dict[str, Any]:
    print("\n[3/5] Verifying Frontier 3: Real PyTorch DPO Preference Harvesting & Training...")
    t0 = time.perf_counter()

    # A. Standalone PreferencePairBuilder + PyTorchDPOCalibrator
    builder = PreferencePairBuilder(scratch_dir=str(DEFAULT_SCRATCH_DIR))
    harvested = builder.harvest_all()
    assert harvested >= 5, f"Expected >=5 harvested pairs from .scratch, got {harvested}"

    with tempfile.TemporaryDirectory() as tmpdir:
        st_jsonl = str(Path(tmpdir) / "dpo_st.jsonl")
        st_pt = str(Path(tmpdir) / "dpo_st.pt")
        builder.export_jsonl(st_jsonl)
        cal = PyTorchDPOCalibrator(beta=0.1, lr=2e-3, seed=42)
        st_rep = cal.train(builder.pairs, steps=20, batch_size=16, jsonl_path=st_jsonl, weights_path=st_pt)
        assert st_rep.final_loss < st_rep.initial_loss, st_rep
        assert st_rep.final_reward_margin > st_rep.initial_reward_margin, st_rep
        assert os.path.exists(st_jsonl) and os.path.getsize(st_jsonl) > 0
        assert os.path.exists(st_pt) and os.path.getsize(st_pt) > 0

    # B. Via ReasoningModule.distill_preferences_dpo(steps=20, ...) writing canonical artifacts
    extra = [
        {
            "prompt": "[python] Substituir loop O(N) de soma de quadrados por fórmula fechada O(1) verificada no Z3.",
            "chosen": "def sum_sq(n):\n    return (n - 1) * n * (2 * n - 1) // 6\n# PROVED Z3",
            "rejected": "def sum_sq(n):\n    total = 0\n    for i in range(n):\n        total += i * i\n    return total\n# O(N) lento",
            "margin": 2.5,
            "metadata": {"source": "stress_sota_v4", "lang": "python"},
        }
    ]
    api_rep = mod.distill_preferences_dpo(
        steps=20,
        scratch_dir=str(DEFAULT_SCRATCH_DIR),
        extra_pairs=extra,
        jsonl_path=str(DEFAULT_JSONL_PATH),
        weights_path=str(DEFAULT_WEIGHTS_PATH),
    )
    assert api_rep["pairs_harvested"] >= 5, api_rep
    assert api_rep["final_loss"] < api_rep["initial_loss"], api_rep
    assert api_rep["final_reward_margin"] > api_rep["initial_reward_margin"], api_rep
    assert os.path.exists(api_rep["jsonl_path"]) and os.path.getsize(api_rep["jsonl_path"]) > 0
    assert os.path.exists(api_rep["adapter_weights_path"]) and os.path.getsize(api_rep["adapter_weights_path"]) > 0

    reloaded = PyTorchDPOCalibrator(beta=0.1, lr=2e-3, seed=42)
    reloaded.load_weights(api_rep["adapter_weights_path"])
    probe = reloaded.score_pair(
        prompt=extra[0]["prompt"],
        chosen=extra[0]["chosen"],
        rejected=extra[0]["rejected"],
    )
    assert probe["reward_margin"] > 0.0, probe

    elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 2)
    print(
        f"  [PASS] Online PyTorch DPO: pairs={api_rep['pairs_harvested']}, "
        f"loss={api_rep['initial_loss']:.6f}->{api_rep['final_loss']:.6f} (-{api_rep['loss_reduction_pct']}%), "
        f"margin={api_rep['initial_reward_margin']:.4f}->{api_rep['final_reward_margin']:.4f}, "
        f"reload_margin={probe['reward_margin']:.4f} ({elapsed_ms} ms)"
    )
    return {
        "standalone": st_rep.to_dict(),
        "reasoning_module": api_rep,
        "reload_probe": probe,
        "elapsed_ms": elapsed_ms,
    }


def verify_frontier_4_varentropy_escalation(mod: ReasoningModule) -> Dict[str, Any]:
    print("\n[4/5] Verifying Frontier 4: Varentropy-Gated Adaptive Escalation (`optimize(..., auto_escalate=True)`)...")
    t0 = time.perf_counter()

    base_code = (
        "def run_benchmark():\n"
        "    total = 0\n"
        "    for i in range(220000):\n"
        "        total += i * i\n"
        "    return total\n"
    )
    buggy_off_by_one = (
        "def run_benchmark():\n"
        "    return 220000 * (220000 + 1) * (2 * 220000 + 1) // 6\n"
    )
    buggy_divisor = (
        "def run_benchmark():\n"
        "    return (220000 - 1) * 220000 * (2 * 220000 - 1) // 3\n"
    )
    bad_initial = [("off_by_one_bug", buggy_off_by_one), ("bad_divisor_bug", buggy_divisor)]

    # Verify varentropy gating respects auto_escalate=False vs auto_escalate=True
    r_no_esc = mod.optimize(
        base_code,
        lang="python",
        auto_escalate=False,
        mcts_generations=0,
        initial_candidates=bad_initial,
    )
    assert r_no_esc["ok"] is False and r_no_esc["stage"] == "none", r_no_esc

    r_esc = mod.optimize(
        base_code,
        lang="python",
        auto_escalate=True,
        mcts_generations=0,
        initial_candidates=bad_initial,
    )
    assert r_esc["ok"] is True and r_esc["stage"] == "autonomy_escalated_v4", r_esc
    assert r_esc["speedup"] > 10.0, r_esc
    assert r_esc["autonomy_report"]["converged"] is True, r_esc["autonomy_report"]
    assert r_esc["autonomy_report"]["formal_status"] == "PROVED", r_esc["autonomy_report"]
    assert r_esc["realtime_hw"].get("ok") is True and r_esc["realtime_hw"]["cycle_speedup"] > 10.0, r_esc["realtime_hw"]
    assert "<REALTIME_HW_GRADIENT>" in r_esc["realtime_hw"]["textgrad_feedback"], r_esc["realtime_hw"]
    assert "ttc_budget" in r_esc and "quadrant" in r_esc["ttc_budget"], r_esc

    elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 2)
    print(
        f"  [PASS] Varentropy Escalation: stage={r_esc['stage']}, ttc={r_esc['ttc_budget']['quadrant']}/"
        f"{r_esc['ttc_budget']['ttc_policy']['mode']}, status={r_esc['autonomy_report']['formal_status']}, "
        f"speedup={r_esc['speedup']:.2f}x, rt_cycle_speedup={r_esc['realtime_hw']['cycle_speedup']:.2f}x ({elapsed_ms} ms)"
    )
    return {
        "auto_escalate_false_stage": r_no_esc["stage"],
        "stage": r_esc["stage"],
        "strategy": r_esc["strategy"],
        "speedup": r_esc["speedup"],
        "ttc_budget": r_esc["ttc_budget"],
        "autonomy_formal_status": r_esc["autonomy_report"]["formal_status"],
        "autonomy_iterations": r_esc["autonomy_report"]["iterations_run"],
        "realtime_hw_cycle_speedup": r_esc["realtime_hw"]["cycle_speedup"],
        "realtime_hw_regimes": f"{r_esc['realtime_hw']['base_regime']}->{r_esc['realtime_hw']['cand_regime']}",
        "elapsed_ms": elapsed_ms,
    }


def verify_cli_v4_subcommands() -> Dict[str, Any]:
    print("\n[5/5] Verifying SOTA v4 CLI Subcommands (verify-native, polyglot, dpo-distill)...")
    t0 = time.perf_counter()
    api_script = str(URE_ROOT / "reasoning_api.py")

    p_vn = subprocess.run(
        [sys.executable, api_script, "verify-native", "--lang", "cpp"],
        capture_output=True, text=True, timeout=30,
    )
    assert p_vn.returncode == 0, f"CLI verify-native failed: {p_vn.stderr}"
    d_vn = json.loads(p_vn.stdout)
    assert d_vn["passed"] is True and d_vn["formal_status"] == "PROVED" and d_vn["backend"] == "llvm_z3_bitvec", d_vn

    p_pg = subprocess.run(
        [sys.executable, api_script, "polyglot", "--lang", "go"],
        capture_output=True, text=True, timeout=45,
    )
    assert p_pg.returncode == 0, f"CLI polyglot failed: {p_pg.stderr}"
    d_pg = json.loads(p_pg.stdout)
    assert d_pg["ok"] is True and d_pg["lang"] == "go" and d_pg["tokens_used"] == 0, d_pg

    p_dpo = subprocess.run(
        [sys.executable, api_script, "dpo-distill", "--steps", "20"],
        capture_output=True, text=True, timeout=60,
    )
    assert p_dpo.returncode == 0, f"CLI dpo-distill failed: {p_dpo.stderr}"
    d_dpo = json.loads(p_dpo.stdout)
    assert d_dpo["pairs_harvested"] >= 5 and d_dpo["final_loss"] < d_dpo["initial_loss"], d_dpo

    elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 2)
    print(
        f"  [PASS] CLI v4 Subcommands: verify-native={d_vn['formal_status']}, "
        f"polyglot(go)={d_pg['speedup']}x/{d_pg['cycle_speedup']}x, "
        f"dpo-distill(loss={d_dpo['initial_loss']}->{d_dpo['final_loss']}) ({elapsed_ms} ms)"
    )
    return {
        "verify_native_status": d_vn["formal_status"],
        "polyglot_go_speedup": d_pg["speedup"],
        "polyglot_go_cycle_speedup": d_pg["cycle_speedup"],
        "dpo_distill_final_loss": d_dpo["final_loss"],
        "dpo_distill_final_margin": d_dpo["final_reward_margin"],
        "elapsed_ms": elapsed_ms,
    }


def main() -> int:
    print("=" * 80)
    print("AETHERMIND SOTA v4 END-TO-END EMPIRICAL VERIFICATION SUITE")
    print("=" * 80)
    t_start = time.perf_counter()

    mod = ReasoningModule(llm_url="http://127.0.0.1:8088/v1")

    f1 = verify_frontier_1_llvm_z3_and_lean4(mod)
    f2 = verify_frontier_2_native_hw_and_polyglot(mod)
    f3 = verify_frontier_3_online_dpo(mod)
    f4 = verify_frontier_4_varentropy_escalation(mod)
    cli = verify_cli_v4_subcommands()

    total_ms = round((time.perf_counter() - t_start) * 1000.0, 2)
    summary = {
        "suite": "stress_sota_v4",
        "ok": True,
        "total_elapsed_ms": total_ms,
        "frontier_1_llvm_z3_lean4": f1,
        "frontier_2_native_hw_polyglot": f2,
        "frontier_3_online_dpo": f3,
        "frontier_4_varentropy_escalation": f4,
        "cli_subcommands": cli,
    }

    out_path = FORGECORE_ROOT / ".scratch" / "stress_sota_v4_results.json"
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(summary, indent=2, ensure_ascii=False), encoding="utf-8")

    print("\n" + "=" * 80)
    print(f"ALL 4 SOTA v4 FRONTIERS + CLI VERIFIED (100% PASS, {total_ms} ms)")
    print(f"Proof JSON saved to: {out_path}")
    print("=" * 80)
    return 0


if __name__ == "__main__":
    sys.exit(main())
