#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
AetherMind SOTA v6 — Certificação Unificada Global (`certify_world_sota_v6.py`)

Executa todas as frentes empíricas reais (sem mocks) e emite o scorecard comparativo final em:
`F:\\tools\\forge_core\\.scratch\\WORLD_SOTA_V6_SCORECARD.json`.
"""

from __future__ import annotations

import json
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any, Dict, List

FORGECORE_ROOT = Path(__file__).resolve().parent.parent
URE_ROOT = Path(r"F:\AetherMind_Universal_Reasoning_Engine")
for _p in (str(FORGECORE_ROOT), str(URE_ROOT)):
    if _p not in sys.path:
        sys.path.insert(0, _p)


def _run_cmd(name: str, argv: List[str], timeout_s: int = 180) -> Dict[str, Any]:
    t0 = time.perf_counter()
    try:
        proc = subprocess.run(argv, capture_output=True, text=True, timeout=timeout_s, encoding="utf-8", errors="replace")
        dt_ms = round((time.perf_counter() - t0) * 1000.0, 2)
        tail = "\n".join(((proc.stdout or "") + "\n" + (proc.stderr or "")).strip().splitlines()[-12:])
        return {
            "name": name,
            "ok": proc.returncode == 0,
            "returncode": proc.returncode,
            "elapsed_ms": dt_ms,
            "tail": tail,
        }
    except Exception as exc:
        dt_ms = round((time.perf_counter() - t0) * 1000.0, 2)
        return {"name": name, "ok": False, "returncode": -1, "elapsed_ms": dt_ms, "tail": f"{type(exc).__name__}: {exc}"}


def _check_llvm_z3_v3() -> Dict[str, Any]:
    from llvm_z3_prover import LLVMZ3Prover

    prover = LLVMZ3Prover()
    r_inl = prover.prove_cpp_equivalence(
        "__attribute__((noinline)) int add_mul(int a, int b) { return (a + b) * 2; }\n"
        "int solve(int x, int y) { return add_mul(x, y) - y; }",
        "int solve(int x, int y) { return 2 * x + y; }",
        func_name="solve",
        opt_level="-O1",
    )
    r_fp = prover.prove_cpp_equivalence(
        "double dbl(double a){ return a + a; }",
        "double dbl(double a){ return 2.0 * a; }",
        func_name="dbl",
    )
    r_fp_bad = prover.prove_cpp_equivalence(
        "double bad(double a){ return a + a; }",
        "double bad(double a){ return 3.0 * a; }",
        func_name="bad",
    )
    ok = (
        r_inl.get("status") == "PROVED"
        and r_fp.get("status") == "PROVED"
        and r_fp_bad.get("status") == "COUNTEREXAMPLE"
    )
    return {
        "name": "llvm_z3_v3_inlining_and_ieee754",
        "ok": ok,
        "helper_inline": r_inl.get("status"),
        "ieee_fp_proved": r_fp.get("status"),
        "ieee_fp_counterexample": r_fp_bad.get("status"),
    }


def _check_ure_honesty_and_ipc() -> Dict[str, Any]:
    from gear import UniversalReasoningGear
    from transepistemic_graph import TransEpistemicKnowledgeGraph, build_reference_transepistemic_scenario
    from symbolic_mcts import SymbolicMCTS, MAPElitesArchive

    g = UniversalReasoningGear()
    caps = g.gear_capabilities()
    vk_cap = caps["vulkan_radeon"]
    vk_honest = (
        (vk_cap["mode"] == "VULKAN_SPIRV_GPU_LIVE" and vk_cap["gpu_dispatch_live"] is True)
        or (vk_cap["mode"] == "CPU_SIMD_NUMPY" and vk_cap["gpu_dispatch_live"] is False)
    )
    honest_ok = (
        vk_honest
        and caps["cpsat_ortools"]["mode"] == "native_ortools"
        and caps["lean4_prover"]["mode"] in ("lean_binary_missing", "native_lean4", "lean", "lake")
    )
    g.zenoh_wire.open()
    received: List[Dict[str, Any]] = []
    t = threading.Thread(
        target=lambda: received.extend(g.zenoh_wire.connect_tcp_subscriber(max_events=1, timeout_s=3.0)),
        daemon=True,
    )
    t.start()
    time.sleep(0.15)
    evt_id = g.zenoh_wire.publish("certify/ping", {"ok": True})
    t.join(timeout=3.0)
    ipc_ok = len(received) == 1 and received[0]["event_id"] == evt_id and g.zenoh_wire.backend_capability()["real_ipc"]
    g.zenoh_wire.close()

    kg, _, _ = build_reference_transepistemic_scenario()
    p_kg = kg.save_state()
    kg2 = TransEpistemicKnowledgeGraph.load_state(p_kg)
    persist_ok = len(kg2.claims) > 0 and len(kg2.entities) == len(kg.entities)

    return {
        "name": "ure_honesty_tcp_ipc_and_persistence",
        "ok": bool(honest_ok and ipc_ok and persist_ok),
        "honest_caps": honest_ok,
        "real_tcp_ipc": ipc_ok,
        "disk_persistence": persist_ok,
    }


def _check_sdk_sse_and_unified_optimize() -> Dict[str, Any]:
    from reasoning_api import ReasoningModule
    from reasoning_client import ReasoningClient
    from reasoning_proxy_server import create_proxy_server

    mod = ReasoningModule()
    base = (
        "def sum_sq(n):\n    t = 0\n    for i in range(n):\n        t += i * i\n    return t\n"
        "def run_benchmark():\n    return sum_sq(1200)\n"
    )
    cand = "def sum_sq(n):\n    return (n - 1) * n * (2 * n - 1) // 6\ndef run_benchmark():\n    return sum_sq(1200)\n"
    opt_res = mod.optimize(base, initial_candidates=[("cf", cand)], mcts_generations=0)
    pareto_ok = bool(opt_res.get("ok") and "evaluator_cascade_pareto" in opt_res.get("stages_executed", []))

    srv = create_proxy_server(host="127.0.0.1", port=0, backend_url="http://127.0.0.1:8088/v1", quiet=True)
    port = srv.server_address[1]
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()
    try:
        cli = ReasoningClient(base_url=f"http://127.0.0.1:{port}", timeout_s=90.0)
        h = cli.health()
        chunks = list(
            cli.stream_chat(
                mode="mcts",
                messages=[{"role": "user", "content": f"```python\n{base}\n```"}],
            )
        )
        metrics = cli.metrics()
        sdk_ok = (
            h.get("ok") is True
            and h.get("protocol_version") == "v6"
            and len(chunks) >= 2
            and metrics.get("sse_streams_total", 0) >= 1
        )
    finally:
        srv.shutdown()
        srv.server_close()
        th.join(timeout=3.0)

    return {
        "name": "unified_optimize_pareto_and_sdk_sse",
        "ok": bool(pareto_ok and sdk_ok),
        "pareto_unified": pareto_ok,
        "sdk_sse_metrics": sdk_ok,
    }


def main() -> int:
    t0 = time.perf_counter()
    checks: List[Dict[str, Any]] = []

    run_tests_py = sys.executable
    py313 = Path(r"C:\Users\juanp\AppData\Local\Programs\Python\Python313\python.exe")
    if py313.exists():
        try:
            lock_data = json.loads((FORGECORE_ROOT / "ENVIRONMENT.lock.json").read_text(encoding="utf-8"))
            if lock_data.get("environment", {}).get("python", "").startswith("3.13."):
                run_tests_py = str(py313)
        except Exception:
            pass
    checks.append(_run_cmd("forge_core_run_tests_T9", [run_tests_py, str(FORGECORE_ROOT / "tests" / "run_tests.py")], timeout_s=1200))
    checks.append(_run_cmd("reasoning_api_v5_v6_suite", [sys.executable, str(URE_ROOT / "test_reasoning_api.py")], timeout_s=1200))
    checks.append(_run_cmd("bench_repo_scale_multifile", [sys.executable, str(FORGECORE_ROOT / "benchmarks" / "bench_repo_scale.py")], timeout_s=300))
    checks.append(_run_cmd("effibenchx_js_bwrap_smoke", [sys.executable, str(FORGECORE_ROOT / "benchmarks" / "effibenchx.py"), "--run", "--smoke", "--lang", "javascript", "--limit", "3", "--isolate"], timeout_s=240))
    checks.append(_run_cmd("effibenchx_go_smoke", [sys.executable, str(FORGECORE_ROOT / "benchmarks" / "effibenchx.py"), "--run", "--smoke", "--lang", "golang", "--limit", "2"], timeout_s=180))
    checks.append(_run_cmd("effibenchx_java_smoke", [sys.executable, str(FORGECORE_ROOT / "benchmarks" / "effibenchx.py"), "--run", "--smoke", "--lang", "java", "--limit", "3"], timeout_s=240))
    checks.append(_check_llvm_z3_v3())
    checks.append(_check_ure_honesty_and_ipc())
    checks.append(_check_sdk_sse_and_unified_optimize())
    checks.append(_run_cmd("sota_v7_metacog_and_integrity", [sys.executable, str(FORGECORE_ROOT / "tests" / "verify_sota_v7_metacog.py")], timeout_s=240))
    checks.append(_run_cmd("sota_v8_industrial_top1", [sys.executable, str(FORGECORE_ROOT / "tests" / "verify_sota_v8_industrial.py")], timeout_s=240))
    checks.append(_run_cmd("sota_v9_world_scale", [sys.executable, str(FORGECORE_ROOT / "tests" / "verify_sota_v9_world_scale.py")], timeout_s=240))
    checks.append(_run_cmd("sota_v10_teto_industrial", [sys.executable, str(FORGECORE_ROOT / "tests" / "verify_sota_v10_teto_industrial.py")], timeout_s=240))
    checks.append(_run_cmd("sota_v11_max_stress_and_gaps", [sys.executable, str(FORGECORE_ROOT / "tests" / "verify_sota_v11_max_stress.py")], timeout_s=300))

    all_ok = all(bool(c.get("ok")) for c in checks)
    scorecard: Dict[str, Any] = {
        "version": "SOTA_v11_ABSOLUTE_ENGINEERING_CEILING",
        "all_ok": all_ok,
        "passed_gates": sum(1 for c in checks if c.get("ok")),
        "total_gates": len(checks),
        "elapsed_s": round(time.perf_counter() - t0, 2),
        "checks": checks,
    }
    try:
        from cryptographic_governance import ManifestIntegrityGuard
        cert = ManifestIntegrityGuard.sign_certificate({
            "version": scorecard["version"],
            "all_ok": scorecard["all_ok"],
            "passed_gates": scorecard["passed_gates"],
            "total_gates": scorecard["total_gates"],
            "gate_names": [c.get("name") for c in checks],
        })
        scorecard["cryptographic_certificate"] = {
            "scheme": cert["scheme"],
            "jcs_sha256": cert["jcs_sha256"],
            "public_key_hex": cert["public_key_hex"],
            "key_id": cert["key_id"],
            "signature_hex": cert["signature_hex"],
            "verified": ManifestIntegrityGuard.verify_certificate(cert)["ok"],
        }
    except Exception as exc:
        scorecard["cryptographic_certificate"] = {"verified": False, "error": str(exc)}
    out_path = FORGECORE_ROOT / ".scratch" / "WORLD_SOTA_V6_SCORECARD.json"
    out_path.write_text(json.dumps(scorecard, indent=2, ensure_ascii=False), encoding="utf-8")
    print(json.dumps(scorecard, indent=2, ensure_ascii=False))
    return 0 if all_ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
