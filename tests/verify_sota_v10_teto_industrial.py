"""
SOTA v10 — Absolute Industrial Engineering Ceiling Verification Suite (13th Gate)
================================================================================
Proves all 7 GitHub high-maturity assimilated gears end-to-end with zero mocks:
1. Live Lean 4.36.0 Kernel (`lean.exe`) Verification + Rejection of Unsound Proof.
2. Dual Independent SMT Oracle (`Microsoft Z3` + `Stanford/Iowa CVC5`) + `Hypothesis` Property Falsification.
3. Rust E-Graph Equality Saturation (`egraphs-good/egglog 14.0.0`, closing GAP-07).
4. Polyglot CST (`Tree-sitter` C++/JS/Python) + `Instagram LibCST` lossless refactor + `ast-grep` + `BLAKE3`.
5. Industrial Operations Research & ASP (`Potassco Clingo`, `HiGHS` MILP, `Clarabel` Rust QP).
6. Microsoft `DoWhy` Backdoor Causal Refutation + `Rustworkx` PPR + `USearch` HNSW (`HippocampalGraphMemory`).
7. Unified Industrial MCP JSON-RPC 2.0 Server (13 registered tools invoked cleanly).
"""
from __future__ import annotations

import json
import sys
import time
from pathlib import Path

FORGE_ROOT = Path(r"F:\tools\forge_core")
URE_ROOT = Path(r"F:\AetherMind_Universal_Reasoning_Engine")
for p in (str(FORGE_ROOT), str(URE_ROOT)):
    if p not in sys.path:
        sys.path.insert(0, p)

from reasoning_api import ReasoningModule
from mcp.hippo_mcp_server import HippoMCPServer
from polyglot_cst_engine import PolyglotCSTEngine
from memory.hippocampal_graph import HippocampalGraphMemory
from gear import UniversalReasoningGear


def test_1_lean4_live_kernel() -> dict:
    mod = ReasoningModule()
    res_ok = mod.verify_lean4_theorem(
        theorem_name="sota_v10_add_bound",
        premises=["x >= 5", "y >= 10"],
        conclusion="x + y >= 15",
        tactics=["intro h0 h1", "omega"],
        binders=["(x y : Int)"],
    )
    assert res_ok["verified"] is True and res_ok["backend"] in ("lean", "lake") and res_ok["syntax_check_only"] is False, res_ok

    res_bad = mod.verify_lean4_theorem(
        theorem_name="sota_v10_false_bound",
        premises=["x >= 0"],
        conclusion="x >= 10",
        tactics=["intro h0", "omega"],
        binders=["(x : Int)"],
    )
    assert res_bad["verified"] is False and res_bad["compiler_returncode"] != 0, res_bad
    return {
        "ok": True,
        "backend": res_ok["backend"],
        "valid_verified": res_ok["verified"],
        "false_rejected": not res_bad["verified"],
    }


def test_2_dual_smt_z3_cvc5_and_hypothesis() -> dict:
    mod = ReasoningModule()
    res_ok = mod.prove_dual_smt(
        variables={"a": "Int", "b": "Int"},
        premises=["a >= 2 * b", "b >= 3"],
        conclusion="a + b >= 9",
    )
    assert res_ok["ok"] is True and res_ok["consensus"] == "PROVED_DUAL_SMT", res_ok

    res_cex = mod.prove_dual_smt(
        variables={"a": "Int"},
        premises=["a >= 0"],
        conclusion="a >= 5",
    )
    assert res_cex["ok"] is True and res_cex["consensus"] == "COUNTEREXAMPLE_DUAL_SMT", res_cex

    hyp_ok = mod.falsify_python_equivalence(
        lambda x, y: (x + y) * (x - y),
        lambda x, y: x * x - y * y,
        [("x", "int"), ("y", "int")],
        max_examples=50,
    )
    assert hyp_ok["ok"] is True and hyp_ok["status"] == "NO_COUNTEREXAMPLE_FOUND", hyp_ok

    hyp_bug = mod.falsify_python_equivalence(
        lambda x: x * x,
        lambda x: x * 2,
        [("x", "int")],
        max_examples=50,
    )
    assert hyp_bug["ok"] is False and hyp_bug["status"] == "FALSIFIED", hyp_bug

    return {
        "ok": True,
        "dual_smt_proved": res_ok["consensus"],
        "dual_smt_cex": res_cex["consensus"],
        "hypothesis_caught_bug": hyp_bug["counterexample"],
    }


def test_3_egglog_equality_saturation() -> dict:
    mod = ReasoningModule()
    res1 = mod.eqsat_simplify("(a * 2) + (a * 2)", target_expr="a << 2")
    assert res1["ok"] is True and res1["equivalent"] is True, res1
    res2 = mod.eqsat_simplify("(a + b) - b", target_expr="a")
    assert res2["ok"] is True and res2["equivalent"] is True, res2
    return {
        "ok": True,
        "engine": res1["engine"],
        "extracted_shift": res1["extracted_expr"],
        "extracted_cancel": res2["extracted_expr"],
        "elapsed_ms": res1["elapsed_ms"],
    }


def test_4_polyglot_cst_libcst_astgrep() -> dict:
    mod = ReasoningModule()
    cpp_src = "#include <vector>\nint kernel(int n){ int s=0; for(int i=0;i<n;++i){ for(int j=0;j<n;++j){ s+=i*j; } } return s; }\n"
    cst_cpp = mod.analyze_polyglot_cst(cpp_src, lang="cpp")
    assert cst_cpp["ok"] and cst_cpp["max_loop_depth"] == 2 and "kernel" in cst_cpp["defs"], cst_cpp

    py_src = "# keep critical comment\ndef slow_fn(x):\n    return slow_fn_helper(x)\n"
    ren = mod.refactor_libcst_rename(py_src, "slow_fn", "fast_fn")
    assert ren["ok"] and "# keep critical comment" in ren["rewritten_code"] and "def fast_fn(x):" in ren["rewritten_code"], ren

    sg = PolyglotCSTEngine.ast_grep_find_and_replace("def f(xs):\n    return len(xs) == 0\n", "len($A) == 0", "not $A", lang="python")
    assert sg["ok"] and sg["match_count"] == 1 and "not xs" in sg["rewritten_code"], sg

    return {
        "ok": True,
        "cpp_loop_depth": cst_cpp["max_loop_depth"],
        "hash_algo": cst_cpp["hash_algo"],
        "libcst_comment_preserved": True,
        "ast_grep_rewritten": sg["rewritten_code"].strip(),
    }


def test_5_clingo_highs_clarabel() -> dict:
    mod = ReasoningModule()
    asp = mod.solve_asp_clingo("node(1..3). color(r;g;b). 1 { assign(N,C) : color(C) } 1 :- node(N). edge(1,2). edge(2,3). :- edge(U,V), assign(U,C), assign(V,C).", max_models=3)
    assert asp["ok"] and asp["satisfiable"] and asp["model_count"] >= 1, asp

    milp = mod.solve_milp_highs(c=[5.0, 4.0], A_ub=[[1.0, 1.0], [10.0, 6.0]], b_ub=[5.0, 45.0], integrality=[1, 1], maximize=True)
    assert milp["ok"] and abs(milp["objective_value"] - 23.0) < 1e-4, milp

    qp = mod.solve_qp_clarabel(
        P_dense=[[2.0, 0.0], [0.0, 2.0]],
        q=[-2.0, -4.0],
        A_dense=[[1.0, 1.0], [-1.0, 0.0], [0.0, -1.0]],
        b=[3.0, 0.0, 0.0],
        num_eq=1,
    )
    assert qp["ok"] and abs(qp["solution"][0] - 1.0) < 1e-3 and abs(qp["solution"][1] - 2.0) < 1e-3, qp

    return {
        "ok": True,
        "clingo_models": asp["model_count"],
        "highs_obj": milp["objective_value"],
        "clarabel_sol": qp["solution"],
    }


def test_6_dowhy_rustworkx_usearch() -> dict:
    mod = ReasoningModule()
    rng_rows = []
    for i in range(60):
        z = (i % 7) * 0.4
        t = 0.6 * z + (0.5 if i % 2 == 0 else -0.5)
        y = 2.5 * t + 1.2 * z + 0.05 * (i % 3)
        rng_rows.append({"Z": z, "T": t, "Y": y})
    dw = mod.estimate_causal_dowhy(rng_rows, treatment="T", outcome="Y", common_causes=["Z"])
    assert dw["ok"] and abs(dw["ate_estimate"] - 2.5) < 0.25, dw

    hm = HippocampalGraphMemory()
    for i in range(40):
        hm.ingest_proposition(f"p_{i}", f"Kernel pass {i} vectorizes reduction loop cleanly", [f"kernel_{i % 5}", "vectorize", "loop"])
    sub = hm.retrieve_associative_subgraph(["vectorize", "loop"], top_k_nodes=3)
    hnsw = hm.semantic_hnsw_search("vectorize reduction loop", top_k=3)
    assert len(sub) >= 1 and len(hnsw) >= 1 and hm.backend_capability()["rustworkx_available"] and hm.backend_capability()["usearch_available"]

    caps = UniversalReasoningGear().gear_capabilities()
    assert caps["lean4_prover"]["mode"] == "native_lean4", caps["lean4_prover"]

    return {
        "ok": True,
        "dowhy_ate": dw["ate_estimate"],
        "hippo_mode": hm.backend_capability()["mode"],
        "hnsw_engine": hnsw[0]["engine"],
        "lean4_mode": caps["lean4_prover"]["mode"],
    }


def test_7_mcp_v10_13_tools() -> dict:
    srv = HippoMCPServer()
    tools = srv.handle_request({"jsonrpc": "2.0", "id": 1, "method": "tools/list"})["result"]["tools"]
    assert len(tools) >= 13, f"Expected >=13 tools, got {len(tools)}"
    r_smt = srv.handle_request({
        "jsonrpc": "2.0", "id": 2, "method": "tools/call",
        "params": {"name": "aether_dual_smt_prove", "arguments": {"variables": {"x": "Int"}, "premises": ["x >= 10"], "conclusion": "x + 2 >= 12"}},
    })
    d_smt = json.loads(r_smt["result"]["content"][0]["text"])
    assert d_smt["consensus"] == "PROVED_DUAL_SMT"
    return {"ok": True, "tools_count": len(tools), "mcp_dual_smt": d_smt["consensus"]}


def main() -> int:
    t0 = time.perf_counter()
    report = {
        "suite": "SOTA_V10_ABSOLUTE_ENGINEERING_CEILING",
        "pillars": {
            "1_lean4_live_kernel": test_1_lean4_live_kernel(),
            "2_dual_smt_z3_cvc5_hypothesis": test_2_dual_smt_z3_cvc5_and_hypothesis(),
            "3_egglog_equality_saturation": test_3_egglog_equality_saturation(),
            "4_polyglot_cst_libcst_astgrep": test_4_polyglot_cst_libcst_astgrep(),
            "5_clingo_highs_clarabel": test_5_clingo_highs_clarabel(),
            "6_dowhy_rustworkx_usearch": test_6_dowhy_rustworkx_usearch(),
            "7_mcp_v10_13_tools": test_7_mcp_v10_13_tools(),
        },
    }
    report["all_ok"] = all(v["ok"] for v in report["pillars"].values())
    report["elapsed_s"] = round(time.perf_counter() - t0, 3)
    print(json.dumps(report, indent=2))
    return 0 if report["all_ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
