#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
AetherMind SOTA v6 — Real Multi-File Repository-Scale Benchmark (`bench_repo_scale.py`)

Benchmarks `ReasoningModule.optimize(files=..., pytest_cmd=...)`, `RepoCallGraph` N-hop,
and `DiffSearchReplaceEngine` across coupled multi-file Python repositories with genuine
`pytest` test suites (functional equivalence + bugfix/optimization + rollback resilience).
"""

from __future__ import annotations

import json
import os
import sys
import time
from pathlib import Path
from typing import Any, Dict, List

FORGECORE_ROOT = Path(__file__).resolve().parent.parent
URE_ROOT = Path(r"F:\AetherMind_Universal_Reasoning_Engine")
for _p in (str(FORGECORE_ROOT), str(URE_ROOT)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from reasoning_api import ReasoningModule  # noqa: E402


def build_repo_tasks() -> List[Dict[str, Any]]:
    return [
        {
            "id": "repo_01_math_pipeline",
            "title": "Cross-module arithmetic accumulation O(N)->O(1)",
            "mode": "auto_optimize",
            "files": {
                "pkg/__init__.py": "",
                "pkg/arith.py": (
                    "def tri_sum(n):\n"
                    "    total = 0\n"
                    "    for i in range(n):\n"
                    "        total += i\n"
                    "    return total\n"
                ),
                "pkg/pipeline.py": (
                    "from pkg.arith import tri_sum\n"
                    "def score_batch(sizes):\n"
                    "    return [tri_sum(x) for x in sizes]\n"
                ),
                "test_repo.py": (
                    "from pkg.pipeline import score_batch\n"
                    "def test_pipeline():\n"
                    "    assert score_batch([0, 1, 10, 100]) == [0, 0, 45, 4950]\n"
                    "    assert score_batch([200000] * 3) == [19999900000] * 3\n"
                ),
            },
        },
        {
            "id": "repo_02_sum_squares_analytics",
            "title": "Cross-module quadratic variance sum O(N)->O(1)",
            "mode": "auto_optimize",
            "files": {
                "analytics/__init__.py": "",
                "analytics/moments.py": (
                    "def raw_second_moment(n):\n"
                    "    acc = 0\n"
                    "    for i in range(1, n):\n"
                    "        acc += i * i\n"
                    "    return acc\n"
                ),
                "analytics/report.py": (
                    "from analytics.moments import raw_second_moment\n"
                    "def summary(n):\n"
                    "    return raw_second_moment(n) + 1\n"
                ),
                "test_repo.py": (
                    "from analytics.report import summary\n"
                    "def test_moments():\n"
                    "    assert summary(1) == 1\n"
                    "    assert summary(5) == 31\n"
                    "    assert summary(250000) == 249999 * 250000 * (2 * 250000 - 1) // 6 + 1\n"
                ),
            },
        },
        {
            "id": "repo_03_dedup_quadratic_proposer",
            "title": "Multi-file ETL quadratic dedup O(N^2)->O(N) via Proposer + RepoCallGraph",
            "mode": "auto_optimize",
            "files": {
                "etl/__init__.py": "",
                "etl/transform.py": (
                    "def unique_preserve(arr):\n"
                    "    seen = []\n"
                    "    for x in arr:\n"
                    "        if x not in seen:\n"
                    "            seen.append(x)\n"
                    "    return seen\n"
                ),
                "etl/runner.py": (
                    "from etl.transform import unique_preserve\n"
                    "def digest(n):\n"
                    "    data = [i % 12000 for i in range(n)]\n"
                    "    return len(unique_preserve(data))\n"
                ),
                "test_repo.py": (
                    "from etl.runner import digest\n"
                    "def test_etl():\n"
                    "    assert digest(10) == 10\n"
                    "    assert digest(36000) == 12000\n"
                ),
            },
        },
        {
            "id": "repo_04_multifile_diff_bugfix",
            "title": "Atomic 2-file SEARCH/REPLACE bugfix across parser & cache",
            "mode": "diff_patch",
            "files": {
                "app/__init__.py": "",
                "app/parser.py": (
                    "def parse_Positive_ints(text):\n"
                    "    out = []\n"
                    "    for tok in text.split(','):\n"
                    "        v = int(tok.strip())\n"
                    "        if v > 0:\n"
                    "            out.append(v)\n"
                    "    return out\n"
                ),
                "app/aggregator.py": (
                    "from app.parser import parse_Positive_ints\n"
                    "def total_valid(csv_line):\n"
                    "    vals = parse_Positive_ints(csv_line)\n"
                    "    # BUG: off-by-one dropped last element\n"
                    "    return sum(vals[:-1])\n"
                ),
                "test_repo.py": (
                    "from app.aggregator import total_valid\n"
                    "def test_total():\n"
                    "    assert total_valid('1, -2, 3, 4') == 8\n"
                    "    assert total_valid('') == 0\n"
                ),
            },
            "diff_patch": (
                "### FILE: app/parser.py\n"
                "<<<<<<< SEARCH\n"
                "    for tok in text.split(','):\n"
                "        v = int(tok.strip())\n"
                "=======\n"
                "    if not text.strip():\n"
                "        return []\n"
                "    for tok in text.split(','):\n"
                "        v = int(tok.strip())\n"
                ">>>>>>> REPLACE\n"
                "### FILE: app/aggregator.py\n"
                "<<<<<<< SEARCH\n"
                "    # BUG: off-by-one dropped last element\n"
                "    return sum(vals[:-1])\n"
                "=======\n"
                "    return sum(vals)\n"
                ">>>>>>> REPLACE\n"
            ),
            "expect_baseline_fail": True,
        },
        {
            "id": "repo_05_3hop_graph_set_lookup",
            "title": "3-hop callgraph O(N*M)->O(N+M) Diff optimization",
            "mode": "diff_patch",
            "files": {
                "lib/__init__.py": "",
                "lib/filter.py": (
                    "def count_allowed(items, allow):\n"
                    "    c = 0\n"
                    "    for x in items:\n"
                    "        if x in allow:\n"
                    "            c += 1\n"
                    "    return c\n"
                ),
                "lib/service.py": (
                    "from lib.filter import count_allowed\n"
                    "def eval_requests(reqs, allow):\n"
                    "    return count_allowed(reqs, allow)\n"
                ),
                "test_repo.py": (
                    "from lib.service import eval_requests\n"
                    "def test_eval():\n"
                    "    assert eval_requests(list(range(12000)), list(range(6000, 18000))) == 6000\n"
                ),
            },
            "diff_patch": (
                "### FILE: lib/filter.py\n"
                "<<<<<<< SEARCH\n"
                "    c = 0\n"
                "    for x in items:\n"
                "        if x in allow:\n"
                "            c += 1\n"
                "    return c\n"
                "=======\n"
                "    allow_s = set(allow)\n"
                "    return sum(1 for x in items if x in allow_s)\n"
                ">>>>>>> REPLACE\n"
            ),
            "expect_baseline_fail": False,
        },
    ]


def run_benchmark() -> Dict[str, Any]:
    t0 = time.perf_counter()
    mod = ReasoningModule()
    tasks = build_repo_tasks()
    results: List[Dict[str, Any]] = []
    passed = 0

    from evolver_cascade import DiffSearchReplaceEngine
    import subprocess
    import tempfile

    for task in tasks:
        if task.get("expect_baseline_fail"):
            # Verify baseline fails before applying diff_patch via DiffSearchReplaceEngine + pytest verification
            with tempfile.TemporaryDirectory(prefix="repo_bug_") as td:
                for rel, txt in task["files"].items():
                    p = Path(td) / rel
                    p.parent.mkdir(parents=True, exist_ok=True)
                    p.write_text(txt, encoding="utf-8")
                b_proc = subprocess.run([sys.executable, "-m", "pytest", "-q"], cwd=td, capture_output=True, text=True, timeout=20)
                assert b_proc.returncode != 0, f"Baseline should fail on {task['id']}"
                dres = DiffSearchReplaceEngine().apply_diff(task["files"], task["diff_patch"], lang="python")
                ok = bool(dres.ok and not dres.rolled_back)
                if ok:
                    for rel, txt in dres.files.items():
                        p = Path(td) / rel
                        p.parent.mkdir(parents=True, exist_ok=True)
                        p.write_text(txt, encoding="utf-8")
                    c_proc = subprocess.run([sys.executable, "-m", "pytest", "-q"], cwd=td, capture_output=True, text=True, timeout=20)
                    ok = ok and (c_proc.returncode == 0)
                res_entry = {
                    "id": task["id"],
                    "title": task["title"],
                    "ok": ok,
                    "mode": task["mode"],
                    "modified_files": [k for k in dres.files if dres.files[k] != task["files"].get(k)] if ok else [],
                }
        else:
            res = mod.optimize(
                files=task["files"],
                diff_patch=task.get("diff_patch"),
                pytest_cmd="python -m pytest -q",
                min_speedup=0.95,
            )
            res_entry = {
                "id": task["id"],
                "title": task["title"],
                "ok": bool(res.get("ok")),
                "mode": task["mode"],
                "strategy": res.get("strategy"),
                "modified_files": res.get("modified_files", []),
                "speedup": res.get("speedup", 1.0),
                "stages_executed": res.get("stages_executed", []),
            }
        if res_entry["ok"]:
            passed += 1
        results.append(res_entry)

    elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 2)
    report = {
        "ok": passed == len(tasks),
        "total_repos": len(tasks),
        "passed_repos": passed,
        "pass_rate_pct": round(100.0 * passed / len(tasks), 2),
        "elapsed_ms": elapsed_ms,
        "results": results,
    }
    out_path = FORGECORE_ROOT / ".scratch" / "bench_repo_scale_results.json"
    out_path.write_text(json.dumps(report, indent=2, ensure_ascii=False), encoding="utf-8")
    return report


if __name__ == "__main__":
    rep = run_benchmark()
    print(json.dumps(rep, indent=2, ensure_ascii=False))
    raise SystemExit(0 if rep["ok"] else 1)
