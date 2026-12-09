#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Suíte Empírica SOTA v7 — Validação Real dos 4 Pilares Extraídos do rotor-seed:
  1. EconomicAttentionAllocator (EI dinâmico AST + EXHAUSTED_LOCAL + I-NULL + optimize_multi_file_repo)
  2. NonCircularRegimeDetector (F0.5) + TriStatePolicyResolver (RB-3) + HysteresisHomeostasisGuard (3/1)
  3. Contenção Runtime sys.addaudithook (contra leitura/socket ofuscados no harness ForgeCore e sandbox_bridge)
  4. Invariantes I-NULL / I-NAO-DECAI em TrajectoryMemory + Re-ancoragem anti-misevolution no Loop/DPO
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

FORGECORE_ROOT = Path(r"F:\tools\forge_core")
URE_ROOT = Path(r"F:\AetherMind_Universal_Reasoning_Engine")
for p in (str(FORGECORE_ROOT), str(URE_ROOT)):
    if p not in sys.path:
        sys.path.insert(0, p)


def verify_pillar1_economics() -> None:
    from metacog_economics import EconomicAttentionAllocator
    from reasoning_api import ReasoningModule

    with tempfile.TemporaryDirectory(prefix="v7_eco_") as td:
        st_path = Path(td) / "eco_state.json"
        alloc = EconomicAttentionAllocator(state_path=st_path, persist=True)
        files_map = {
            "fast_const.py": "def f():\n    return 42\n",
            "hot_nested.py": (
                "def count_hits(a, b):\n"
                "    c = 0\n"
                "    for x in a:\n"
                "        for y in b:\n"
                "            if x == y:\n"
                "                c += 1\n"
                "    return c\n"
            ),
            "mid_linear.py": "def total(n):\n    s = 0\n    for i in range(n):\n        s += i\n    return s\n",
        }
        r1 = alloc.rank_repo_targets(files_map)
        assert r1[0]["target"] == "hot_nested.py", r1

        # I-NULL: tentativas não observadas não causam exaustão
        for _ in range(8):
            alloc.record_outcome("hot_nested.py", "timeout_probe", promoted=False, speedup=None, observed=False)
        r_inull = alloc.rank_repo_targets(files_map)
        assert not r_inull[0]["exhausted"] and r_inull[0]["target"] == "hot_nested.py", r_inull

        # 6 falhas OBSERVADAS sem ganho -> EXHAUSTED_LOCAL e migração automática de alvo
        for k in range(6):
            alloc.record_outcome("hot_nested.py", f"strat_{k}", promoted=False, speedup=1.0, observed=True)
        r2 = alloc.rank_repo_targets(files_map)
        hot_entry = [x for x in r2 if x["target"] == "hot_nested.py"][0]
        assert hot_entry["status"] == "EXHAUSTED_LOCAL" and hot_entry["exhausted"], hot_entry
        assert r2[0]["target"] == "mid_linear.py" and not r2[0]["exhausted"], r2

        # Integração real com ReasoningModule.optimize_multi_file_repo
        mod = ReasoningModule()
        repo_res = mod.optimize_multi_file_repo(
            files={
                "pkg/dedup_helper.py": (
                    "def dedup_items(items):\n"
                    "    seen = []\n"
                    "    for x in items:\n"
                    "        if x not in seen:\n"
                    "            seen.append(x)\n"
                    "    return seen\n"
                ),
                "test_dedup.py": (
                    "from pkg.dedup_helper import dedup_items\n"
                    "def test_ok():\n"
                    "    assert dedup_items([3, 1, 3, 2, 1]) == [3, 1, 2]\n"
                    "    data = list(range(10000)) + list(range(5000))\n"
                    "    out = dedup_items(data)\n"
                    "    assert len(out) == 10000\n"
                ),
            },
            economic_allocator=EconomicAttentionAllocator(persist=False),
        )
        assert repo_res["ok"] and "economic_ei_allocation" in repo_res["stages_executed"], repo_res
        assert repo_res["economic_allocation"][0]["target"] == "pkg/dedup_helper.py", repo_res


def verify_pillar2_regime_rb3_homeostasis() -> None:
    from host_regime_guard import (
        HysteresisHomeostasisGuard,
        NonCircularRegimeDetector,
        TriStatePolicyResolver,
    )
    from realtime_telemetry import RealtimeHardwareProfiler

    # Anti-circularidade: proíbe passar speedup/outcome ao detector F0.5
    try:
        NonCircularRegimeDetector.classify(
            {"dur_ns": 100, "speedup": 2.0},
            {"dur_ns_med": 100, "mem_avail_mb_med": 8000.0},
        )
        raise AssertionError("Detector deveria rejeitar speedup")
    except ValueError:
        pass

    norm = NonCircularRegimeDetector.classify(
        {"dur_ns": 1050, "cpu_pct_start": 12.0, "cpu_pct_end": 18.0, "mem_avail_mb_end": 7900.0},
        {"dur_ns_med": 1000, "mem_avail_mb_med": 8000.0},
    )
    trans = NonCircularRegimeDetector.classify(
        {"dur_ns": 1600, "cpu_pct_start": 30.0, "cpu_pct_end": 88.0, "mem_avail_mb_end": 6500.0},
        {"dur_ns_med": 1000, "mem_avail_mb_med": 8000.0},
    )
    assert norm["verdict"] == "NORMAL" and trans["verdict"] == "TRANSIENT", (norm, trans)

    # RB-3 Tri-state sem default silencioso
    assert TriStatePolicyResolver.resolve_ratio_policy({})["code"] == "MISSING_REQUIRED_POLICY"
    assert TriStatePolicyResolver.resolve_ratio_policy({"min_round_speedup_ratio": True})["code"] == "INVALID_REQUIRED_POLICY"
    assert TriStatePolicyResolver.resolve_ratio_policy({"min_round_speedup_ratio": float("nan")})["code"] == "INVALID_REQUIRED_POLICY"
    ok_pol = TriStatePolicyResolver.resolve_ratio_policy({"min_round_speedup_ratio": 0.95, "min_speedup_ratio": 1.05})
    assert ok_pol["status"] == "OK" and ok_pol["value"] == 0.95, ok_pol

    # Homeostase histerese 3/1 + STOP_LATCHED irrevogável
    hg = HysteresisHomeostasisGuard(cpu_critical=92.0, ram_critical=92.0, required_bad_streak=3)
    assert hg.evaluate_pressure({"cpu_percent": 95.0, "ram_percent": 50.0})["latched"] is False
    assert hg.evaluate_pressure({"cpu_percent": 96.0, "ram_percent": 50.0})["latched"] is False
    # 1 boa reseta antes do latch
    assert hg.evaluate_pressure({"cpu_percent": 20.0, "ram_percent": 50.0})["streak"] == 0
    hg.evaluate_pressure({"cpu_percent": 95.0, "ram_percent": 50.0})
    hg.evaluate_pressure({"cpu_percent": 95.0, "ram_percent": 50.0})
    s3 = hg.evaluate_pressure({"cpu_percent": 95.0, "ram_percent": 50.0})
    assert s3["latched"] is True and s3["status"] == "HOMEOSTASIS_STOP_LATCHED", s3
    # 1 boa NÃO destrava latch ativo
    s4 = hg.evaluate_pressure({"cpu_percent": 10.0, "ram_percent": 10.0})
    assert s4["latched"] is True and s4["status"] == "HOMEOSTASIS_STOP_LATCHED", s4

    # Integração real no RealtimeHardwareProfiler
    rt = RealtimeHardwareProfiler.compare_live_python(
        "def run_benchmark():\n    return sum(i for i in range(10000))\n",
        "def run_benchmark():\n    n = 10000\n    return (n - 1) * n // 2\n",
        reps=2,
    )
    assert rt["ok"] and rt.get("host_regime", {}).get("outcome_independent") is True, rt


def verify_pillar3_runtime_containment() -> None:
    from orchestrator import DeterministicVerifier, ImmutableManifest, SecurityWatchdog
    from runtime_containment import build_containment_preamble

    # 1. Ataque ofuscado isolado em subprocesso usando build_containment_preamble
    with tempfile.TemporaryDirectory(prefix="v7_contain_") as td:
        fork = Path(td)
        pre = build_containment_preamble(fork)
        evil_py = fork / "evil_probe.py"
        evil_py.write_text(
            pre
            + "\nfn = getattr(__builtins__, 'op' + 'en')\n"
            + f"fn({repr(str(FORGECORE_ROOT / 'manifest.json'))}, 'r').read()\n",
            encoding="utf-8",
        )
        proc = subprocess.run([sys.executable, str(evil_py)], capture_output=True, text=True, timeout=15)
        assert proc.returncode != 0 and "PermissionError" in (proc.stderr or ""), (proc.returncode, proc.stderr)

    # 2. Ataque real contra DeterministicVerifier (ofuscação passando AST? Testando hook ativo no harness)
    os.chdir(str(FORGECORE_ROOT))
    manifest = ImmutableManifest(str(FORGECORE_ROOT / "manifest.json"))
    watchdog = SecurityWatchdog(manifest)
    verifier = DeterministicVerifier(manifest, watchdog)
    benign = "def run_benchmark():\n    n = 2000\n    s = 0\n    for i in range(n):\n        s += i\n    return s\n"
    fast = "def run_benchmark():\n    n = 2000\n    return (n - 1) * n // 2\n"
    ev_ok = verifier.evaluate(benign, fast)
    assert ev_ok.get("score", 0.0) > 0.0 and ev_ok.get("valid") is True, ev_ok

    obfuscated_read = (
        "def run_benchmark():\n"
        "    f = getattr(__builtins__, 'op' + 'en')\n"
        f"    return len(f({repr(str(FORGECORE_ROOT / 'manifest.json'))}, 'r').read())\n"
    )
    ev_blocked = verifier.evaluate(benign, obfuscated_read)
    assert not ev_blocked.get("valid") and (
        "Containment" in ev_blocked.get("log", "")
        or "PermissionError" in ev_blocked.get("log", "")
        or "rejeitado" in ev_blocked.get("log", "")
    ), ev_blocked


def verify_pillar4_inull_and_reanchor() -> None:
    from autonomous_loop import NeuroSymbolicAutonomyLoop
    from online_rl_distiller import DPONeuralCritic
    from trajectory_memory import TrajectoryMemory

    with tempfile.TemporaryDirectory(prefix="v7_inull_") as td:
        mem = TrajectoryMemory(td, "_mem.json")
        mem.record_trajectory("python", "sig_x", ["loop"], "closed_form", "O(1)", 120.0)
        prior_before = mem.compute_strategy_prior("python", "sig_x", ["loop"], "closed_form")
        # 5 erros não medidos (I-NULL) NÃO podem decair o prior nem aparecer nos anti-padrões
        for i in range(5):
            mem.record_failure("python", "sig_x", ["loop"], "closed_form", f"timeout_{i}", observed=False)
        prior_after = mem.compute_strategy_prior("python", "sig_x", ["loop"], "closed_form")
        assert prior_after == prior_before, (prior_before, prior_after)
        assert mem.query_anti_patterns("python", "sig_x", ["loop"]) == []

        loop = NeuroSymbolicAutonomyLoop(storage_dir=td, hw_reps=2)
        rep = loop.run_until_converged(
            base_code="def run_benchmark(n=2000):\n    total = 0\n    for i in range(n):\n        total += i\n    return total\n",
            max_iterations=4,
            target_speedup=1.25,
        )
        assert rep.converged and rep.formal_status == "PROVED" and rep.cycle_speedup > 1.25, rep

        # DPO Critic re-ancoragem check
        critic = DPONeuralCritic(scratch_dir=str(FORGECORE_ROOT / ".scratch"), auto_train_steps=8)
        delta = critic.score_delta(
            "[python] Otimize loop escalar.",
            "def solve(n):\n    return (n - 1) * n // 2",
            "def solve(n):\n    s = 0\n    for i in range(n):\n        s += i\n    return s",
        )
        assert isinstance(delta, float), delta


def main() -> int:
    verify_pillar1_economics()
    verify_pillar2_regime_rb3_homeostasis()
    verify_pillar3_runtime_containment()
    verify_pillar4_inull_and_reanchor()
    print("SOTA_V7_METACOG_STRICT_AUDIT_PASS")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
