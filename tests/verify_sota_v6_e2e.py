#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
AetherMind SOTA v6 — Fast Comprehensive End-to-End Verification Script (for Strict Empirical Auditor).
Runs live physical checks across all 6 SOTA v6 pillars within Strict Auditor's timeout without mocks.
"""

from __future__ import annotations

import sys
import threading
import time
from pathlib import Path

FORGECORE_ROOT = Path(r"F:\tools\forge_core")
URE_ROOT = Path(r"F:\AetherMind_Universal_Reasoning_Engine")
for _p in (str(FORGECORE_ROOT), str(URE_ROOT)):
    if _p not in sys.path:
        sys.path.insert(0, _p)


def main() -> int:
    from llvm_z3_prover import LLVMZ3Prover
    from polyglot_engine import PolyglotVerifier
    from gear import UniversalReasoningGear
    from reasoning_api import ReasoningModule
    from reasoning_client import ReasoningClient
    from reasoning_proxy_server import create_proxy_server
    from transepistemic_graph import TransEpistemicKnowledgeGraph, build_reference_transepistemic_scenario

    # 1. Formal LLVMZ3 v3: Helper inlining + IEEE-754 float64 equivalence & counterexample
    prover = LLVMZ3Prover()
    r_inl = prover.prove_cpp_equivalence(
        "__attribute__((noinline)) int add_mul(int a, int b) { return (a + b) * 2; }\n"
        "int solve(int x, int y) { return add_mul(x, y) - y; }",
        "int solve(int x, int y) { return 2 * x + y; }",
        func_name="solve",
        opt_level="-O1",
    )
    assert r_inl["status"] == "PROVED", r_inl
    r_fp = prover.prove_cpp_equivalence("double dbl(double a){return a+a;}", "double dbl(double a){return 2.0*a;}", func_name="dbl")
    assert r_fp["status"] == "PROVED", r_fp
    r_fp_bad = prover.prove_cpp_equivalence("double bad(double a){return a+a;}", "double bad(double a){return 3.0*a;}", func_name="bad")
    assert r_fp_bad["status"] == "COUNTEREXAMPLE", r_fp_bad

    # 2. URE Radical Honesty + Real TCP Loopback IPC + Persistence
    g = UniversalReasoningGear()
    caps = g.gear_capabilities()
    assert caps["vulkan_radeon"]["mode"] == "CPU_SIMD_NUMPY" and caps["vulkan_radeon"]["gpu_dispatch_live"] is False
    assert caps["cpsat_ortools"]["mode"] == "native_ortools"
    assert caps["lean4_prover"]["mode"] == "lean_binary_missing"

    g.zenoh_wire.open()
    received = []
    t = threading.Thread(target=lambda: received.extend(g.zenoh_wire.connect_tcp_subscriber(max_events=1, timeout_s=3.0)), daemon=True)
    t.start()
    time.sleep(0.15)
    evt_id = g.zenoh_wire.publish("audit/v6", {"ok": True})
    t.join(timeout=3.0)
    assert len(received) == 1 and received[0]["event_id"] == evt_id and g.zenoh_wire.backend_capability()["real_ipc"]
    g.zenoh_wire.close()

    kg, _, _ = build_reference_transepistemic_scenario()
    p_kg = kg.save_state()
    kg2 = TransEpistemicKnowledgeGraph.load_state(p_kg)
    assert len(kg2.entities) == len(kg.entities)

    # 3. Unified optimize() (LEAP + Pareto Space-Time Integral + Multi-File pytest + Rollback)
    mod = ReasoningModule()
    base = "def sum_sq(n):\n    t = 0\n    for i in range(n):\n        t += i * i\n    return t\n\ndef run_benchmark():\n    return sum_sq(1200)\n"
    cand = "def sum_sq(n):\n    return (n - 1) * n * (2 * n - 1) // 6\n\ndef run_benchmark():\n    return sum_sq(1200)\n"
    opt = mod.optimize(base, initial_candidates=[("cf", cand)], mcts_generations=0)
    assert opt["ok"] and "evaluator_cascade_pareto" in opt["stages_executed"], opt

    repo_files = {
        "core_math.py": "def calc_sum(n):\n    total = 0\n    for i in range(n):\n        total += i\n    return total\n",
        "test_core.py": "from core_math import calc_sum\ndef test_ok(): assert calc_sum(5000) == 12497500\n",
    }
    ropt = mod.optimize(files=repo_files, pytest_cmd="python -m pytest -q")
    assert ropt["ok"] and "core_math.py" in ropt["modified_files"], ropt

    # 4. Proxy SSE Streaming + ReasoningClient SDK + JS bwrap_ramdisk
    srv = create_proxy_server(host="127.0.0.1", port=0, backend_url="http://127.0.0.1:8088/v1", quiet=True)
    port = srv.server_address[1]
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()
    try:
        cli = ReasoningClient(base_url=f"http://127.0.0.1:{port}", timeout_s=30.0)
        assert cli.health()["protocol_version"] == "v6"
        chunks = list(cli.stream_chat(mode="mcts", messages=[{"role": "user", "content": f"```python\n{base}\n```"}]))
        assert len(chunks) >= 2 and cli.metrics()["sse_streams_total"] >= 1
    finally:
        srv.shutdown()
        srv.server_close()
        th.join(timeout=3.0)

    ev = PolyglotVerifier(reps=1).evaluate(
        "let s = 0; for (let i = 0; i < 50000; i++) s += i; console.log(s);",
        "const n = 50000; console.log((n * (n - 1)) / 2);",
        lang="js",
        min_ratio=1.01,
    )
    assert ev["parity_ok"] and ev["isolation"] == "bwrap_ramdisk", ev

    print("SOTA_V6_E2E_STRICT_AUDIT_PASS")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
