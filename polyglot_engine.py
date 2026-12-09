#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Polyglot Optimization & Deterministic Verification Engine (`polyglot_engine.py`).

Completes all 6 EffiBench-X languages alongside Python/C/C++/Rust by providing
zero-token pattern optimization, isolated compilation/execution, exact stdout parity,
interleaved A-B-B-A latency measurement, Win32 `HWTelemetry` CPU-cycle profiling,
and optional `AetherMindProposerAgent` LLM escalation for:
  - JavaScript (`js` / Node.js)
  - Go (`go`)
  - Java (`java`)
"""

import json
import os
import re
import shutil
import statistics
import subprocess
import sys
import tempfile
import threading
import time
import urllib.parse
import urllib.request
from dataclasses import dataclass
from typing import Any, Dict, List, Optional, Tuple

_THIS_DIR = os.path.dirname(os.path.abspath(__file__))
if _THIS_DIR not in sys.path:
    sys.path.insert(0, _THIS_DIR)

try:
    from hw_telemetry import HWTelemetry, ProcessHWMetrics
except ImportError:
    from .hw_telemetry import HWTelemetry, ProcessHWMetrics


try:
    from evolver_cascade import ASTNoveltyJudge, EvaluatorCascade, ParetoSpaceTimeSelector
except ImportError:
    ASTNoveltyJudge = None  # type: ignore[assignment]
    EvaluatorCascade = None  # type: ignore[assignment]
    ParetoSpaceTimeSelector = None  # type: ignore[assignment]


def normalize_polyglot_lang(lang: str) -> str:
    """Normalizes polyglot language aliases to canonical `'js' | 'go' | 'java' | 'ruby'`."""
    l = (lang or "").strip().lower()
    if l in ("js", "javascript", "node", "nodejs", "ecmascript"):
        return "js"
    if l in ("go", "golang"):
        return "go"
    if l in ("java", "jdk"):
        return "java"
    if l in ("rb", "ruby"):
        return "ruby"
    return l


def _scratch_root() -> str:
    """Chooses scratch directory with most free space (avoiding low-space TEMP drives)."""
    candidates = [
        os.environ.get("FORGECORE_SCRATCH"),
        os.path.join(_THIS_DIR, ".scratch"),
        tempfile.gettempdir(),
    ]
    best, best_free = None, -1
    for c in candidates:
        if not c:
            continue
        try:
            os.makedirs(c, exist_ok=True)
            free = shutil.disk_usage(c).free
        except OSError:
            continue
        if free > best_free:
            best, best_free = c, free
    return best or tempfile.gettempdir()


def resolve_polyglot_runtimes() -> Dict[str, Optional[str]]:
    """Resolves verified Node.js, Go, javac, and java executables on this host."""
    def _pick(env_key: str, which_name: str, fallbacks: List[str]) -> Optional[str]:
        env_val = os.environ.get(env_key)
        if env_val and os.path.exists(env_val):
            return env_val
        found = shutil.which(which_name)
        if found and os.path.exists(found):
            return found
        for fb in fallbacks:
            if fb and os.path.exists(fb):
                return fb
        return None

    node_bin = _pick(
        "FORGECORE_NODE",
        "node",
        [
            r"C:\Program Files\nodejs\node.exe",
            r"C:\Program Files (x86)\nodejs\node.exe",
        ],
    )
    go_bin = _pick(
        "FORGECORE_GO",
        "go",
        [
            r"C:\Program Files\Go\bin\go.exe",
            r"C:\Go\bin\go.exe",
        ],
    )

    jdk_fallbacks_javac = [
        r"C:\Program Files\Microsoft\jdk-17.0.18.8-hotspot\bin\javac.exe",
    ]
    jdk_fallbacks_java = [
        r"C:\Program Files\Microsoft\jdk-17.0.18.8-hotspot\bin\java.exe",
    ]
    for base_jdk_dir in (r"C:\Program Files\Microsoft", r"C:\Program Files\Java", r"C:\Program Files\Eclipse Adoptium"):
        if os.path.isdir(base_jdk_dir):
            try:
                for entry in sorted(os.listdir(base_jdk_dir), reverse=True):
                    jc = os.path.join(base_jdk_dir, entry, "bin", "javac.exe")
                    jv = os.path.join(base_jdk_dir, entry, "bin", "java.exe")
                    if os.path.exists(jc):
                        jdk_fallbacks_javac.append(jc)
                    if os.path.exists(jv):
                        jdk_fallbacks_java.append(jv)
            except OSError:
                pass

    javac_bin = _pick("FORGECORE_JAVAC", "javac", jdk_fallbacks_javac)
    java_bin = _pick("FORGECORE_JAVA", "java", jdk_fallbacks_java)
    ruby_bin = _pick(
        "FORGECORE_RUBY",
        "ruby",
        [
            r"C:\Ruby33-x64\bin\ruby.exe",
            r"C:\Ruby32-x64\bin\ruby.exe",
            r"C:\Ruby31-x64\bin\ruby.exe",
        ],
    )
    return {
        "node": node_bin,
        "go": go_bin,
        "javac": javac_bin,
        "java": java_bin,
        "ruby": ruby_bin,
    }


class PolyglotBank:
    """
    Stage 1.5 zero-token pattern-based algebraic & algorithmic optimizers
    for JavaScript (`js`), Go (`go`), Java (`java`), and Ruby (`ruby`).
    Every proposed rewrite is strictly a candidate validated by `PolyglotVerifier`.
    """

    # ------------------------------------------------------------------
    # JavaScript Optimizers
    # ------------------------------------------------------------------
    _JS_AP_RE_RELAXED = re.compile(
        r"(?P<indent>[ \t]*)(?P<decl>let|var)\s+(?P<acc>[A-Za-z_]\w*)\s*=\s*(?P<init>0n?)\s*;\s*\r?\n"
        r"[ \t]*for\s*\(\s*(?:let|var)\s+(?P<idx>[A-Za-z_]\w*)\s*=\s*(?P<start>\d+n?|[A-Za-z_]\w*)\s*;\s*"
        r"(?P=idx)\s*(?P<cmp><=|<)\s*(?P<limit>\d+n?|[A-Za-z_]\w*(?:\.\w+)*)\s*;\s*"
        r"(?:(?P=idx)\+\+|\+\+(?P=idx)|(?P=idx)\s*\+=\s*1n?)\s*\)\s*"
        r"(?:\{\s*)?(?P=acc)\s*\+=\s*(?P=idx)\s*;?(?:\s*\})?",
        re.MULTILINE,
    )

    _JS_SUM_SQ_RE = re.compile(
        r"(?P<indent>[ \t]*)(?P<decl>let|var)\s+(?P<acc>[A-Za-z_]\w*)\s*=\s*(?P<init>0n?)\s*;\s*\r?\n"
        r"[ \t]*for\s*\(\s*(?:let|var)\s+(?P<idx>[A-Za-z_]\w*)\s*=\s*(?P<start>[01]n?)\s*;\s*"
        r"(?P=idx)\s*(?P<cmp><=|<)\s*(?P<limit>\d+n?|[A-Za-z_]\w*(?:\.\w+)*)\s*;\s*"
        r"(?:(?P=idx)\+\+|\+\+(?P=idx)|(?P=idx)\s*\+=\s*1n?)\s*\)\s*"
        r"(?:\{\s*)?(?P=acc)\s*\+=\s*(?P=idx)\s*\*\s*(?P=idx)\s*;?(?:\s*\})?",
        re.MULTILINE,
    )

    _JS_STR_CONCAT_RE = re.compile(
        r"(?P<indent>[ \t]*)(?P<decl>let|var)\s+(?P<str>[A-Za-z_]\w*)\s*=\s*(?:''|\"\")\s*;\s*\r?\n"
        r"[ \t]*for\s*\((?P<hdr>[^)]+)\)\s*\{\s*\r?\n"
        r"[ \t]*(?P=str)\s*(?:\+=\s*(?P<expr1>[^;\r\n]+)|=\s*(?P=str)\s*\+\s*(?P<expr2>[^;\r\n]+))\s*;\s*\r?\n"
        r"[ \t]*\}",
        re.MULTILINE,
    )

    _JS_PUSH_PREALLOC_RE = re.compile(
        r"(?P<indent>[ \t]*)(?P<decl>const|let|var)\s+(?P<arr>[A-Za-z_]\w*)\s*=\s*\[\s*\]\s*;\s*\r?\n"
        r"[ \t]*for\s*\(\s*(?P<idecl>let|var)\s+(?P<idx>[A-Za-z_]\w*)\s*=\s*0\s*;\s*"
        r"(?P=idx)\s*<\s*(?P<limit>\d+|[A-Za-z_]\w*(?:\.\w+)*)\s*;\s*"
        r"(?:(?P=idx)\+\+|\+\+(?P=idx))\s*\)\s*\{\s*\r?\n"
        r"[ \t]*(?P=arr)\.push\(\s*(?P<expr>[^;\r\n]+)\s*\)\s*;\s*\r?\n"
        r"[ \t]*\}",
        re.MULTILINE,
    )

    _JS_INCLUDES_DEDUP_RE = re.compile(
        r"(?P<indent>[ \t]*)(?P<decl>const|let|var)\s+(?P<seen>[A-Za-z_]\w*)\s*=\s*\[\s*\]\s*;\s*\r?\n"
        r"[ \t]*for\s*\((?P<hdr>[^)]+)\)\s*\{\s*\r?\n"
        r"[ \t]*if\s*\(\s*!\s*(?P=seen)\.includes\(\s*(?P<item>[^)]+?)\s*\)\s*\)\s*"
        r"(?:\{\s*)?(?P=seen)\.push\(\s*(?P=item)\s*\)\s*;?(?:\s*\})?\s*\r?\n"
        r"[ \t]*\}",
        re.MULTILINE,
    )

    @classmethod
    def _js_arithmetic_progression(cls, code: str) -> Optional[str]:
        m = cls._JS_AP_RE_RELAXED.search(code)
        if not m:
            return None
        ind = m.group("indent")
        decl = m.group("decl")
        acc = m.group("acc")
        is_big = m.group("init").endswith("n") or m.group("start").endswith("n") or m.group("limit").endswith("n")
        start = m.group("start")
        limit = m.group("limit")
        cmp_op = m.group("cmp").strip()

        if is_big:
            s_expr = f"BigInt({start})" if not start.endswith("n") else start
            l_expr = f"BigInt({limit})" if not limit.endswith("n") else limit
            end_expr = f"({l_expr} + 1n)" if cmp_op == "<=" else l_expr
            repl = (
                f"{ind}{decl} {acc} = (() => {{\n"
                f"{ind}    const _s = {s_expr}, _e = {end_expr};\n"
                f"{ind}    const _k = _e > _s ? (_e - _s) : 0n;\n"
                f"{ind}    return _k > 0n ? (_k * (_s + _e - 1n)) / 2n : 0n;\n"
                f"{ind}}})();"
            )
        else:
            end_expr = f"(BigInt({limit}) + 1n)" if cmp_op == "<=" else f"BigInt({limit})"
            repl = (
                f"{ind}{decl} {acc} = (() => {{\n"
                f"{ind}    const _s = BigInt({start}), _e = {end_expr};\n"
                f"{ind}    const _k = _e > _s ? (_e - _s) : 0n;\n"
                f"{ind}    return _k > 0n ? Number((_k * (_s + _e - 1n)) / 2n) : 0;\n"
                f"{ind}}})();"
            )
        return code[:m.start()] + repl + code[m.end():]

    @classmethod
    def _js_sum_of_squares(cls, code: str) -> Optional[str]:
        m = cls._JS_SUM_SQ_RE.search(code)
        if not m:
            return None
        ind = m.group("indent")
        decl = m.group("decl")
        acc = m.group("acc")
        is_big = m.group("init").endswith("n") or m.group("limit").endswith("n")
        limit = m.group("limit")
        cmp_op = m.group("cmp").strip()

        if is_big:
            l_expr = limit if limit.endswith("n") else f"BigInt({limit})"
            n_expr = l_expr if cmp_op == "<=" else f"({l_expr} - 1n)"
            repl = (
                f"{ind}{decl} {acc} = (() => {{\n"
                f"{ind}    const _n = {n_expr};\n"
                f"{ind}    return _n > 0n ? (_n * (_n + 1n) * (2n * _n + 1n)) / 6n : 0n;\n"
                f"{ind}}})();"
            )
        else:
            n_expr = f"BigInt({limit})" if cmp_op == "<=" else f"(BigInt({limit}) - 1n)"
            repl = (
                f"{ind}{decl} {acc} = (() => {{\n"
                f"{ind}    const _n = {n_expr};\n"
                f"{ind}    return _n > 0n ? Number((_n * (_n + 1n) * (2n * _n + 1n)) / 6n) : 0;\n"
                f"{ind}}})();"
            )
        return code[:m.start()] + repl + code[m.end():]

    @classmethod
    def _js_string_builder(cls, code: str) -> Optional[str]:
        m = cls._JS_STR_CONCAT_RE.search(code)
        if not m:
            return None
        ind = m.group("indent")
        decl = m.group("decl")
        svar = m.group("str")
        hdr = m.group("hdr")
        expr = (m.group("expr1") or m.group("expr2") or "").strip()
        if not expr:
            return None
        parts = f"_fc_parts_{svar}"
        repl = (
            f"{ind}const {parts} = [];\n"
            f"{ind}for ({hdr}) {{\n"
            f"{ind}    {parts}.push({expr});\n"
            f"{ind}}}\n"
            f"{ind}{decl} {svar} = {parts}.join(\"\");"
        )
        return code[:m.start()] + repl + code[m.end():]

    @classmethod
    def _js_array_prealloc(cls, code: str) -> Optional[str]:
        m = cls._JS_PUSH_PREALLOC_RE.search(code)
        if not m:
            return None
        ind = m.group("indent")
        decl = m.group("decl")
        arr = m.group("arr")
        idecl = m.group("idecl")
        idx = m.group("idx")
        limit = m.group("limit")
        expr = m.group("expr").strip()
        repl = (
            f"{ind}{decl} {arr} = new Array({limit});\n"
            f"{ind}for ({idecl} {idx} = 0; {idx} < {limit}; {idx}++) {{\n"
            f"{ind}    {arr}[{idx}] = {expr};\n"
            f"{ind}}}"
        )
        return code[:m.start()] + repl + code[m.end():]

    @classmethod
    def _js_includes_to_set(cls, code: str) -> Optional[str]:
        m = cls._JS_INCLUDES_DEDUP_RE.search(code)
        if not m:
            return None
        ind = m.group("indent")
        decl = m.group("decl")
        seen = m.group("seen")
        hdr = m.group("hdr")
        item = m.group("item").strip()
        set_var = f"_fc_set_{seen}"
        repl = (
            f"{ind}{decl} {seen} = [];\n"
            f"{ind}const {set_var} = new Set();\n"
            f"{ind}for ({hdr}) {{\n"
            f"{ind}    if (!{set_var}.has({item})) {{\n"
            f"{ind}        {set_var}.add({item});\n"
            f"{ind}        {seen}.push({item});\n"
            f"{ind}    }}\n"
            f"{ind}}}"
        )
        return code[:m.start()] + repl + code[m.end():]

    # ------------------------------------------------------------------
    # Go Optimizers
    # ------------------------------------------------------------------
    _GO_AP_RE = re.compile(
        r"(?P<indent>[ \t]*)(?:(?P<acc1>[A-Za-z_]\w*)\s*:=\s*(?P<cast1>int64\()?\s*0\s*\)?|"
        r"var\s+(?P<acc2>[A-Za-z_]\w*)\s+(?P<vtype>int64|int)\s*(?:=\s*0)?)\s*\r?\n"
        r"[ \t]*for\s+(?P<idx>[A-Za-z_]\w*)\s*:=\s*(?P<start>\d+|[A-Za-z_]\w*)\s*;\s*"
        r"(?P=idx)\s*(?P<cmp><=|<)\s*(?P<limit>\d+|[A-Za-z_]\w*(?:\.\w+)*)\s*;\s*"
        r"(?P=idx)\+\+\s*\{\s*\r?\n"
        r"[ \t]*(?P<acc_use>[A-Za-z_]\w*)\s*\+=\s*(?P<rhs>(?:int64\()?\s*(?P=idx)\s*\)?)\s*\r?\n"
        r"[ \t]*\}",
        re.MULTILINE,
    )

    _GO_SUM_SQ_RE = re.compile(
        r"(?P<indent>[ \t]*)(?:(?P<acc1>[A-Za-z_]\w*)\s*:=\s*(?P<cast1>int64\()?\s*0\s*\)?|"
        r"var\s+(?P<acc2>[A-Za-z_]\w*)\s+(?P<vtype>int64|int)\s*(?:=\s*0)?)\s*\r?\n"
        r"[ \t]*for\s+(?P<idx>[A-Za-z_]\w*)\s*:=\s*(?P<start>[01])\s*;\s*"
        r"(?P=idx)\s*(?P<cmp><=|<)\s*(?P<limit>\d+|[A-Za-z_]\w*(?:\.\w+)*)\s*;\s*"
        r"(?P=idx)\+\+\s*\{\s*\r?\n"
        r"[ \t]*(?P<acc_use>[A-Za-z_]\w*)\s*\+=\s*(?:int64\()?\s*(?P=idx)\s*\)?\s*\*\s*(?:int64\()?\s*(?P=idx)\s*\)?\s*\r?\n"
        r"[ \t]*\}",
        re.MULTILINE,
    )

    _GO_STR_CONCAT_RE = re.compile(
        r"(?P<indent>[ \t]*)(?P<svar>[A-Za-z_]\w*)\s*:=\s*\"\"\s*\r?\n"
        r"[ \t]*for\s+(?P<hdr>[^{]+)\{\s*\r?\n"
        r"[ \t]*(?P=svar)\s*(?:\+=\s*(?P<expr1>[^\r\n]+)|=\s*(?P=svar)\s*\+\s*(?P<expr2>[^\r\n]+))\s*\r?\n"
        r"[ \t]*\}",
        re.MULTILINE,
    )

    _GO_SLICE_PREALLOC_RE = re.compile(
        r"(?P<indent>[ \t]*)(?:(?P<arr1>[A-Za-z_]\w*)\s*:=\s*\[\](?P<t1>[A-Za-z0-9_\[\]*]+)\{\s*\}|"
        r"var\s+(?P<arr2>[A-Za-z_]\w*)\s+\[\](?P<t2>[A-Za-z0-9_\[\]*]+))\s*\r?\n"
        r"(?P<loop>[ \t]*for\s+(?P<idx>[A-Za-z_]\w*)\s*:=\s*0\s*;\s*(?P=idx)\s*<\s*(?P<limit>\d+|[A-Za-z_]\w*)\s*;\s*(?P=idx)\+\+\s*\{\s*\r?\n"
        r"[ \t]*(?P<arr_use>[A-Za-z_]\w*)\s*=\s*append\(\s*(?P=arr_use)\s*,\s*(?P<expr>[^\r\n]+)\)\s*\r?\n"
        r"[ \t]*\})",
        re.MULTILINE,
    )

    @staticmethod
    def _ensure_go_import(code: str, pkg: str) -> str:
        if re.search(rf'"{re.escape(pkg)}"', code):
            return code
        block_m = re.search(r"import\s*\(", code)
        if block_m:
            return code[:block_m.end()] + f'\n\t"{pkg}"' + code[block_m.end():]
        single_m = re.search(r'import\s+"([^"]+)"', code)
        if single_m:
            existing = single_m.group(1)
            repl = f'import (\n\t"{existing}"\n\t"{pkg}"\n)'
            return code[:single_m.start()] + repl + code[single_m.end():]
        pkg_m = re.search(r"package\s+\w+\s*\r?\n", code)
        if pkg_m:
            return code[:pkg_m.end()] + f'import "{pkg}"\n' + code[pkg_m.end():]
        return code

    @classmethod
    def _go_arithmetic_progression(cls, code: str) -> Optional[str]:
        m = cls._GO_AP_RE.search(code)
        if not m:
            return None
        acc = m.group("acc1") or m.group("acc2")
        if not acc or m.group("acc_use") != acc:
            return None
        ind = m.group("indent")
        is_int64 = bool(m.group("cast1")) or m.group("vtype") == "int64" or "int64(" in m.group("rhs")
        start = m.group("start")
        limit = m.group("limit")
        cmp_op = m.group("cmp").strip()
        end_expr = f"(int64({limit}) + 1)" if cmp_op == "<=" else f"int64({limit})"
        s_var = f"_fc_s_{acc}"
        e_var = f"_fc_e_{acc}"
        k_var = f"_fc_k_{acc}"
        sum_expr = f"({k_var} * ({s_var} + {e_var} - 1) / 2)"
        final_assign = f"{acc} := {sum_expr}" if is_int64 and m.group("acc1") else (
            f"var {acc} int64 = {sum_expr}" if is_int64 else (
                f"{acc} := int({sum_expr})" if m.group("acc1") else f"var {acc} int = int({sum_expr})"
            )
        )
        repl = (
            f"{ind}{s_var} := int64({start})\n"
            f"{ind}{e_var} := {end_expr}\n"
            f"{ind}{k_var} := {e_var} - {s_var}\n"
            f"{ind}if {k_var} < 0 {{ {k_var} = 0 }}\n"
            f"{ind}{final_assign}"
        )
        return code[:m.start()] + repl + code[m.end():]

    @classmethod
    def _go_sum_of_squares(cls, code: str) -> Optional[str]:
        m = cls._GO_SUM_SQ_RE.search(code)
        if not m:
            return None
        acc = m.group("acc1") or m.group("acc2")
        if not acc or m.group("acc_use") != acc:
            return None
        ind = m.group("indent")
        is_int64 = bool(m.group("cast1")) or m.group("vtype") == "int64" or "int64(" in m.group(0)
        limit = m.group("limit")
        cmp_op = m.group("cmp").strip()
        n_expr = f"int64({limit})" if cmp_op == "<=" else f"(int64({limit}) - 1)"
        n_var = f"_fc_n_{acc}"
        val_expr = f"({n_var} * ({n_var} + 1) * (2*{n_var} + 1) / 6)"
        if m.group("acc1"):
            decl_line = f"{acc} := {val_expr}" if is_int64 else f"{acc} := int({val_expr})"
        else:
            decl_line = f"var {acc} int64 = {val_expr}" if is_int64 else f"var {acc} int = int({val_expr})"
        repl = (
            f"{ind}{n_var} := {n_expr}\n"
            f"{ind}if {n_var} < 0 {{ {n_var} = 0 }}\n"
            f"{ind}{decl_line}"
        )
        return code[:m.start()] + repl + code[m.end():]

    @classmethod
    def _go_strings_builder(cls, code: str) -> Optional[str]:
        m = cls._GO_STR_CONCAT_RE.search(code)
        if not m:
            return None
        ind = m.group("indent")
        svar = m.group("svar")
        hdr = m.group("hdr").strip()
        expr = (m.group("expr1") or m.group("expr2") or "").strip()
        if not expr:
            return None
        sb_var = f"_fc_sb_{svar}"
        repl = (
            f"{ind}var {sb_var} strings.Builder\n"
            f"{ind}for {hdr} {{\n"
            f"{ind}\t{sb_var}.WriteString({expr})\n"
            f"{ind}}}\n"
            f"{ind}{svar} := {sb_var}.String()"
        )
        new_code = code[:m.start()] + repl + code[m.end():]
        return cls._ensure_go_import(new_code, "strings")

    @classmethod
    def _go_slice_prealloc(cls, code: str) -> Optional[str]:
        m = cls._GO_SLICE_PREALLOC_RE.search(code)
        if not m:
            return None
        arr = m.group("arr1") or m.group("arr2")
        elem_t = m.group("t1") or m.group("t2")
        if not arr or m.group("arr_use") != arr or not elem_t:
            return None
        ind = m.group("indent")
        limit = m.group("limit")
        repl = f"{ind}{arr} := make([]{elem_t}, 0, {limit})\n{m.group('loop')}"
        return code[:m.start()] + repl + code[m.end():]

    # ------------------------------------------------------------------
    # Java Optimizers
    # ------------------------------------------------------------------
    _JAVA_AP_RE = re.compile(
        r"(?P<indent>[ \t]*)(?P<dtype>long|int)\s+(?P<acc>[A-Za-z_]\w*)\s*=\s*0L?\s*;\s*\r?\n"
        r"[ \t]*for\s*\(\s*(?:long|int)\s+(?P<idx>[A-Za-z_]\w*)\s*=\s*(?P<start>\d+L?|[A-Za-z_]\w*)\s*;\s*"
        r"(?P=idx)\s*(?P<cmp><=|<)\s*(?P<limit>\d+L?|[A-Za-z_]\w*(?:\.\w+(?:\(\))?)*)\s*;\s*"
        r"(?:(?P=idx)\+\+|\+\+(?P=idx))\s*\)\s*"
        r"(?:\{\s*)?(?P=acc)\s*\+=\s*(?P=idx)\s*;(?:\s*\})?",
        re.MULTILINE,
    )

    _JAVA_SUM_SQ_RE = re.compile(
        r"(?P<indent>[ \t]*)(?P<dtype>long|int)\s+(?P<acc>[A-Za-z_]\w*)\s*=\s*0L?\s*;\s*\r?\n"
        r"[ \t]*for\s*\(\s*(?:long|int)\s+(?P<idx>[A-Za-z_]\w*)\s*=\s*(?P<start>[01]L?)\s*;\s*"
        r"(?P=idx)\s*(?P<cmp><=|<)\s*(?P<limit>\d+L?|[A-Za-z_]\w*(?:\.\w+(?:\(\))?)*)\s*;\s*"
        r"(?:(?P=idx)\+\+|\+\+(?P=idx))\s*\)\s*"
        r"(?:\{\s*)?(?P=acc)\s*\+=\s*(?:\(long\)\s*)?(?P=idx)\s*\*\s*(?:\(long\)\s*)?(?P=idx)\s*;(?:\s*\})?",
        re.MULTILINE,
    )

    _JAVA_STR_CONCAT_RE = re.compile(
        r"(?P<indent>[ \t]*)String\s+(?P<svar>[A-Za-z_]\w*)\s*=\s*\"\"\s*;\s*\r?\n"
        r"[ \t]*for\s*\((?P<hdr>[^)]+)\)\s*\{\s*\r?\n"
        r"[ \t]*(?P=svar)\s*(?:\+=\s*(?P<expr1>[^;\r\n]+)|=\s*(?P=svar)\s*\+\s*(?P<expr2>[^;\r\n]+))\s*;\s*\r?\n"
        r"[ \t]*\}",
        re.MULTILINE,
    )

    _JAVA_LIST_PREALLOC_RE = re.compile(
        r"(?P<indent>[ \t]*)(?P<decl>(?:List|ArrayList)<[^>]*>\s+(?P<lst>[A-Za-z_]\w*)\s*=\s*new\s+ArrayList<[^>]*>)\(\s*\)\s*;\s*\r?\n"
        r"(?P<loop>[ \t]*for\s*\(\s*int\s+(?P<idx>[A-Za-z_]\w*)\s*=\s*0\s*;\s*(?P=idx)\s*<\s*(?P<limit>\d+|[A-Za-z_]\w*)\s*;\s*(?:(?P=idx)\+\+|\+\+(?P=idx))\s*\)\s*\{\s*\r?\n"
        r"[ \t]*(?P=lst)\.add\([^\r\n;]+\)\s*;\s*\r?\n"
        r"[ \t]*\})",
        re.MULTILINE,
    )

    @classmethod
    def _java_arithmetic_progression(cls, code: str) -> Optional[str]:
        m = cls._JAVA_AP_RE.search(code)
        if not m:
            return None
        ind = m.group("indent")
        dtype = m.group("dtype")
        acc = m.group("acc")
        start = m.group("start")
        limit = m.group("limit")
        cmp_op = m.group("cmp").strip()
        end_expr = f"((long)({limit}) + 1L)" if cmp_op == "<=" else f"(long)({limit})"
        s_var = f"_fc_s_{acc}"
        e_var = f"_fc_e_{acc}"
        k_var = f"_fc_k_{acc}"
        sum_var = f"_fc_sum_{acc}"
        cast = "(int)" if dtype == "int" else ""
        repl = (
            f"{ind}long {s_var} = (long)({start}), {e_var} = {end_expr};\n"
            f"{ind}long {k_var} = Math.max(0L, {e_var} - {s_var});\n"
            f"{ind}long {sum_var} = ({k_var} > 0L) ? (({k_var} % 2L == 0L) ? ({k_var} / 2L) * ({s_var} + {e_var} - 1L) : {k_var} * (({s_var} + {e_var} - 1L) / 2L)) : 0L;\n"
            f"{ind}{dtype} {acc} = {cast}{sum_var};"
        )
        return code[:m.start()] + repl + code[m.end():]

    @classmethod
    def _java_sum_of_squares(cls, code: str) -> Optional[str]:
        m = cls._JAVA_SUM_SQ_RE.search(code)
        if not m:
            return None
        ind = m.group("indent")
        dtype = m.group("dtype")
        acc = m.group("acc")
        limit = m.group("limit")
        cmp_op = m.group("cmp").strip()
        n_expr = f"(long)({limit})" if cmp_op == "<=" else f"((long)({limit}) - 1L)"
        n_var = f"_fc_n_{acc}"
        a_var = f"_fc_a_{acc}"
        b_var = f"_fc_b_{acc}"
        c_var = f"_fc_c_{acc}"
        cast = "(int)" if dtype == "int" else ""
        repl = (
            f"{ind}long {n_var} = {n_expr};\n"
            f"{ind}long {acc}_val = 0L;\n"
            f"{ind}if ({n_var} > 0L) {{\n"
            f"{ind}    long {a_var} = {n_var}, {b_var} = {n_var} + 1L, {c_var} = 2L * {n_var} + 1L;\n"
            f"{ind}    if ({a_var} % 2L == 0L) {a_var} /= 2L; else {b_var} /= 2L;\n"
            f"{ind}    if ({a_var} % 3L == 0L) {a_var} /= 3L; else if ({b_var} % 3L == 0L) {b_var} /= 3L; else {c_var} /= 3L;\n"
            f"{ind}    {acc}_val = {a_var} * {b_var} * {c_var};\n"
            f"{ind}}}\n"
            f"{ind}{dtype} {acc} = {cast}{acc}_val;"
        )
        return code[:m.start()] + repl + code[m.end():]

    @classmethod
    def _java_string_builder(cls, code: str) -> Optional[str]:
        m = cls._JAVA_STR_CONCAT_RE.search(code)
        if not m:
            return None
        ind = m.group("indent")
        svar = m.group("svar")
        hdr = m.group("hdr").strip()
        expr = (m.group("expr1") or m.group("expr2") or "").strip()
        if not expr:
            return None
        sb_var = f"_fc_sb_{svar}"
        repl = (
            f"{ind}StringBuilder {sb_var} = new StringBuilder();\n"
            f"{ind}for ({hdr}) {{\n"
            f"{ind}    {sb_var}.append({expr});\n"
            f"{ind}}}\n"
            f"{ind}String {svar} = {sb_var}.toString();"
        )
        return code[:m.start()] + repl + code[m.end():]

    @classmethod
    def _java_arraylist_prealloc(cls, code: str) -> Optional[str]:
        m = cls._JAVA_LIST_PREALLOC_RE.search(code)
        if not m:
            return None
        ind = m.group("indent")
        decl = m.group("decl")
        limit = m.group("limit")
        loop = m.group("loop")
        repl = f"{ind}{decl}({limit});\n{loop}"
        return code[:m.start()] + repl + code[m.end():]

    # ------------------------------------------------------------------
    # Ruby Optimizers (ready for Ruby environments)
    # ------------------------------------------------------------------
    _RUBY_AP_RE = re.compile(
        r"(?P<indent>[ \t]*)(?P<acc>[a-z_]\w*)\s*=\s*0\s*\r?\n"
        r"[ \t]*\(\s*(?P<start>\d+|[a-z_]\w*)\s*(?P<dots>\.\.\.|\.\.)\s*(?P<limit>\d+|[a-z_]\w*)\s*\)\.each\s*"
        r"(?:\{\s*\|\s*(?P<idx1>[a-z_]\w*)\s*\|\s*(?P=acc)\s*\+=\s*(?P=idx1)\s*\}|"
        r"do\s*\|\s*(?P<idx2>[a-z_]\w*)\s*\|\s*\r?\n[ \t]*(?P=acc)\s*\+=\s*(?P=idx2)\s*\r?\n[ \t]*end)",
        re.MULTILINE,
    )

    _RUBY_SUM_SQ_RE = re.compile(
        r"(?P<indent>[ \t]*)(?P<acc>[a-z_]\w*)\s*=\s*0\s*\r?\n"
        r"[ \t]*\(\s*(?P<start>[01])\s*(?P<dots>\.\.\.|\.\.)\s*(?P<limit>\d+|[a-z_]\w*)\s*\)\.each\s*"
        r"(?:\{\s*\|\s*(?P<idx1>[a-z_]\w*)\s*\|\s*(?P=acc)\s*\+=\s*(?P=idx1)\s*\*\s*(?P=idx1)\s*\}|"
        r"do\s*\|\s*(?P<idx2>[a-z_]\w*)\s*\|\s*\r?\n[ \t]*(?P=acc)\s*\+=\s*(?P=idx2)\s*\*\s*(?P=idx2)\s*\r?\n[ \t]*end)",
        re.MULTILINE,
    )

    _RUBY_STR_CONCAT_RE = re.compile(
        r"(?P<indent>[ \t]*)(?P<svar>[a-z_]\w*)\s*=\s*(?:''|\"\")\s*\r?\n"
        r"(?P<hdr>[ \t]*[^\r\n]+\.(?:each|times)\s+(?:do|\{)[^\r\n]*)\r?\n"
        r"(?P<body_indent>[ \t]*)(?P=svar)\s*\+=\s*(?P<expr>[^\r\n]+)\r?\n"
        r"(?P<tail>[ \t]*(?:end|\}))",
        re.MULTILINE,
    )

    _RUBY_INCLUDE_DEDUP_RE = re.compile(
        r"(?P<indent>[ \t]*)(?P<seen>[a-z_]\w*)\s*=\s*\[\s*\]\s*\r?\n"
        r"(?P<hdr>[ \t]*(?P<src>[^\r\n]+)\.each\s+do\s*\|\s*(?P<item>[a-z_]\w*)\s*\|\s*)\r?\n"
        r"[ \t]*(?:unless\s+(?P=seen)\.include\?\(\s*(?P=item)\s*\)|if\s*!\s*(?P=seen)\.include\?\(\s*(?P=item)\s*\))\s*\r?\n"
        r"[ \t]*(?P=seen)\s*(?:<<|\.push\()\s*(?P=item)\)?\s*\r?\n"
        r"[ \t]*end\s*\r?\n"
        r"[ \t]*end",
        re.MULTILINE,
    )

    @classmethod
    def _ruby_arithmetic_progression(cls, code: str) -> Optional[str]:
        m = cls._RUBY_AP_RE.search(code)
        if not m:
            return None
        ind = m.group("indent")
        acc = m.group("acc")
        start = m.group("start")
        limit = m.group("limit")
        dots = m.group("dots")
        end_expr = f"({limit} + 1)" if dots == ".." else f"({limit})"
        repl = (
            f"{ind}_fc_s = {start}; _fc_e = {end_expr}; "
            f"_fc_k = _fc_e > _fc_s ? (_fc_e - _fc_s) : 0; "
            f"{acc} = _fc_k > 0 ? (_fc_k * (_fc_s + _fc_e - 1)) / 2 : 0"
        )
        return code[:m.start()] + repl + code[m.end():]

    @classmethod
    def _ruby_sum_of_squares(cls, code: str) -> Optional[str]:
        m = cls._RUBY_SUM_SQ_RE.search(code)
        if not m:
            return None
        ind = m.group("indent")
        acc = m.group("acc")
        limit = m.group("limit")
        dots = m.group("dots")
        n_expr = f"({limit})" if dots == ".." else f"({limit} - 1)"
        repl = (
            f"{ind}_fc_n = {n_expr}; "
            f"{acc} = _fc_n > 0 ? (_fc_n * (_fc_n + 1) * (2 * _fc_n + 1)) / 6 : 0"
        )
        return code[:m.start()] + repl + code[m.end():]

    @classmethod
    def _ruby_string_builder(cls, code: str) -> Optional[str]:
        m = cls._RUBY_STR_CONCAT_RE.search(code)
        if not m:
            return None
        ind = m.group("indent")
        svar = m.group("svar")
        hdr = m.group("hdr")
        b_ind = m.group("body_indent")
        expr = m.group("expr").strip()
        tail = m.group("tail")
        repl = (
            f"{ind}{svar} = +\"\"\n"
            f"{hdr}\n"
            f"{b_ind}{svar} << ({expr})\n"
            f"{tail}"
        )
        return code[:m.start()] + repl + code[m.end():]

    @classmethod
    def _ruby_include_to_set(cls, code: str) -> Optional[str]:
        m = cls._RUBY_INCLUDE_DEDUP_RE.search(code)
        if not m:
            return None
        ind = m.group("indent")
        seen = m.group("seen")
        src = m.group("src").strip()
        repl = f"{ind}{seen} = ({src}).uniq"
        return code[:m.start()] + repl + code[m.end():]

    @classmethod
    def propose(cls, code: str, lang: str) -> List[Tuple[str, str]]:
        """
        Generates 0-token pattern-based candidate optimizations for `lang in ('js', 'go', 'java', 'ruby')`.
        Returns `[(strategy_name, candidate_code), ...]`.
        """
        l = normalize_polyglot_lang(lang)
        proposals: List[Tuple[str, str]] = []
        seen_codes = {code}

        def _add(name: str, cand: Optional[str]) -> None:
            if cand and cand not in seen_codes:
                seen_codes.add(cand)
                proposals.append((name, cand))

        if l == "js":
            _add("js_arithmetic_progression", cls._js_arithmetic_progression(code))
            _add("js_sum_of_squares", cls._js_sum_of_squares(code))
            _add("js_string_builder", cls._js_string_builder(code))
            _add("js_includes_to_set", cls._js_includes_to_set(code))
            _add("js_array_prealloc", cls._js_array_prealloc(code))
        elif l == "go":
            _add("go_arithmetic_progression", cls._go_arithmetic_progression(code))
            _add("go_sum_of_squares", cls._go_sum_of_squares(code))
            _add("go_strings_builder", cls._go_strings_builder(code))
            _add("go_slice_prealloc", cls._go_slice_prealloc(code))
        elif l == "java":
            _add("java_arithmetic_progression", cls._java_arithmetic_progression(code))
            _add("java_sum_of_squares", cls._java_sum_of_squares(code))
            _add("java_string_builder", cls._java_string_builder(code))
            _add("java_arraylist_prealloc", cls._java_arraylist_prealloc(code))
        elif l == "ruby":
            _add("ruby_arithmetic_progression", cls._ruby_arithmetic_progression(code))
            _add("ruby_sum_of_squares", cls._ruby_sum_of_squares(code))
            _add("ruby_string_builder", cls._ruby_string_builder(code))
            _add("ruby_uniq_dedup", cls._ruby_include_to_set(code))

        return proposals


class PolyglotVerifier:
    """
    Deterministic multi-language verifier for JavaScript (`js`), Go (`go`), and Java (`java`).
    Compiles (Go/Java) or syntax-checks (Node.js) baseline & candidate in isolated `.scratch`
    slot directories, verifies exact stdout output parity across deterministic invocations,
    and executes interleaved A-B-B-A benchmarking + Win32 `HWTelemetry.measure_process_hw`.
    """

    def __init__(
        self,
        reps: int = 3,
        cheap_pairs: int = 2,
        min_ratio: float = 1.15,
        compile_timeout_s: float = 45.0,
        exec_timeout_s: float = 15.0,
    ) -> None:
        self.reps = max(1, int(reps))
        self.cheap_pairs = max(1, int(cheap_pairs))
        self.min_ratio = float(min_ratio)
        self.compile_timeout_s = float(compile_timeout_s)
        self.exec_timeout_s = float(exec_timeout_s)
        self.runtimes = resolve_polyglot_runtimes()

    @staticmethod
    def _slot_dir(tag: str) -> str:
        tid = threading.get_ident() % 97
        d = os.path.join(_scratch_root(), "slots", f"poly_{tag}_{tid}")
        os.makedirs(d, exist_ok=True)
        return d

    @staticmethod
    def _java_class_name(code: str) -> str:
        m = re.search(r"\bpublic\s+class\s+([A-Za-z_]\w*)", code)
        if m:
            return m.group(1)
        m2 = re.search(r"\bclass\s+([A-Za-z_]\w*)", code)
        if m2:
            return m2.group(1)
        return "Main"

    @staticmethod
    def _clean_slot_files(slot_dir: str, exts: Tuple[str, ...]) -> None:
        try:
            for fn in os.listdir(slot_dir):
                if fn.endswith(exts):
                    try:
                        os.remove(os.path.join(slot_dir, fn))
                    except OSError:
                        pass
        except OSError:
            pass

    def prepare(self, code: str, lang: str, role: str) -> Tuple[bool, List[str], str]:
        """
        Prepares `code` in an isolated `.scratch` slot directory.
        Returns `(ok, run_cmd, error_or_detail)`.
        """
        l = normalize_polyglot_lang(lang)
        slot_dir = self._slot_dir(f"{l}_{role}")

        if l == "js":
            node_bin = self.runtimes.get("node")
            if not node_bin:
                return False, [], "Node.js runtime not found"
            js_path = os.path.join(slot_dir, f"{role}.js")
            with open(js_path, "w", encoding="utf-8") as f:
                f.write(code)
            try:
                chk = subprocess.run(
                    [node_bin, "--check", js_path],
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    timeout=self.compile_timeout_s,
                    cwd=slot_dir,
                )
                if chk.returncode != 0:
                    return False, [], f"JS syntax error: {(chk.stderr or chk.stdout)[:300]}"
            except Exception as exc:
                return False, [], f"JS check failed: {exc}"
            return True, [node_bin, js_path], slot_dir

        if l == "go":
            go_bin = self.runtimes.get("go")
            if not go_bin:
                return False, [], "Go compiler not found"
            self._clean_slot_files(slot_dir, (".go", ".exe"))
            go_path = os.path.join(slot_dir, "main.go")
            exe_path = os.path.join(slot_dir, f"{role}_bin.exe" if os.name == "nt" else f"{role}_bin")
            with open(go_path, "w", encoding="utf-8") as f:
                f.write(code)
            try:
                bld = subprocess.run(
                    [go_bin, "build", "-o", exe_path, go_path],
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    timeout=self.compile_timeout_s,
                    cwd=slot_dir,
                )
                if bld.returncode != 0:
                    return False, [], f"Go build error: {(bld.stderr or bld.stdout)[:350]}"
            except Exception as exc:
                return False, [], f"Go build failed: {exc}"
            return True, [exe_path], slot_dir

        if l == "java":
            javac_bin = self.runtimes.get("javac")
            java_bin = self.runtimes.get("java")
            if not javac_bin or not java_bin:
                return False, [], "JDK (javac/java) not found"
            self._clean_slot_files(slot_dir, (".java", ".class"))
            cls_name = self._java_class_name(code)
            java_path = os.path.join(slot_dir, f"{cls_name}.java")
            with open(java_path, "w", encoding="utf-8") as f:
                f.write(code)
            try:
                cmp_res = subprocess.run(
                    [javac_bin, java_path],
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    timeout=self.compile_timeout_s,
                    cwd=slot_dir,
                )
                if cmp_res.returncode != 0:
                    return False, [], f"javac error: {(cmp_res.stderr or cmp_res.stdout)[:350]}"
            except Exception as exc:
                return False, [], f"javac failed: {exc}"
            return True, [java_bin, "-cp", slot_dir, cls_name], slot_dir

        if l == "ruby":
            ruby_bin = self.runtimes.get("ruby") or shutil.which("ruby")
            if not ruby_bin:
                return False, [], "ruby binary not found"
            rb_path = os.path.join(slot_dir, f"{role}.rb")
            with open(rb_path, "w", encoding="utf-8") as f:
                f.write(code)
            try:
                chk = subprocess.run(
                    [ruby_bin, "-c", rb_path],
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    timeout=self.compile_timeout_s,
                    cwd=slot_dir,
                )
                if chk.returncode != 0:
                    return False, [], f"Ruby syntax error: {(chk.stderr or chk.stdout)[:300]}"
            except Exception as exc:
                return False, [], f"Ruby check failed: {exc}"
            return True, [ruby_bin, rb_path], slot_dir

        return False, [], f"Unsupported polyglot language: {lang}"

    def _run_capture(self, cmd: List[str], cwd: str) -> Tuple[bool, str, float, str]:
        t0 = time.perf_counter()
        try:
            proc = subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=self.exec_timeout_s,
                cwd=cwd,
            )
            dt_ms = (time.perf_counter() - t0) * 1000.0
            if proc.returncode != 0:
                return False, "", dt_ms, (proc.stderr or f"exit={proc.returncode}")[:300]
            return True, proc.stdout, dt_ms, ""
        except Exception as exc:
            dt_ms = (time.perf_counter() - t0) * 1000.0
            return False, "", dt_ms, str(exc)[:300]

    def evaluate(
        self,
        base_code: str,
        cand_code: str,
        lang: str,
        min_ratio: Optional[float] = None,
    ) -> Dict[str, Any]:
        """
        Compiles/checks `base_code` and `cand_code`, verifies exact stdout parity,
        and performs interleaved A-B-B-A benchmarking + Win32 `HWTelemetry.measure_process_hw`
        including Pareto Space-Time Integral (`space_time_integral = wall_ms * peak_rss_kb`).
        """
        l = normalize_polyglot_lang(lang)
        thresh = self.min_ratio if min_ratio is None else float(min_ratio)

        if l == "ruby" and not (self.runtimes.get("ruby") or shutil.which("ruby")):
            return {
                "valid": False,
                "ok": False,
                "lang": "ruby",
                "stage": "runtime_missing",
                "detail": "ruby binary not found",
                "parity_ok": False,
                "speedup": 0.0,
                "cycle_speedup": 0.0,
                "space_time_integral": 0.0,
                "log": "ruby binary not found",
            }

        ok_b, cmd_b, dir_b = self.prepare(base_code, l, "base")
        if not ok_b:
            return {
                "valid": False,
                "ok": False,
                "lang": l,
                "parity_ok": False,
                "speedup": 0.0,
                "cycle_speedup": 0.0,
                "space_time_integral": 0.0,
                "log": f"Baseline preparation failed: {dir_b}",
            }

        ok_c, cmd_c, dir_c = self.prepare(cand_code, l, "cand")
        if not ok_c:
            return {
                "valid": False,
                "ok": False,
                "lang": l,
                "parity_ok": False,
                "speedup": 0.0,
                "cycle_speedup": 0.0,
                "space_time_integral": 0.0,
                "log": f"Candidate preparation failed: {dir_c}",
            }

        # Deterministic parity check (TITAN bwrap_ramdisk when runtime available in jail, else honest raw host)
        isolation_used = "raw_subprocess"
        if l in ("js", "go", "java"):
            try:
                import tempfile as _tmpmod
                from pathlib import Path as _Path
                from sandbox_bridge import ISO_BWRAP, run_batch_isolated

                ext_map = {"js": "prog.js", "go": "prog.go", "java": f"{self._java_class_name(base_code)}.java"}
                fname = ext_map[l]
                iso_parent = os.path.join(_scratch_root(), "slots")
                os.makedirs(iso_parent, exist_ok=True)
                with _tmpmod.TemporaryDirectory(prefix="poly_iso_", dir=iso_parent) as td_b, _tmpmod.TemporaryDirectory(prefix="poly_iso_", dir=iso_parent) as td_c:
                    (_Path(td_b) / fname).write_text(base_code, encoding="utf-8")
                    (_Path(td_c) / fname).write_text(cand_code, encoding="utf-8")
                    r_b = run_batch_isolated(_Path(td_b), [{"i": 0, "prog": fname, "stdin": "", "timeout_s": self.exec_timeout_s}], timeout_total=45)
                    r_c = run_batch_isolated(_Path(td_c), [{"i": 0, "prog": fname, "stdin": "", "timeout_s": self.exec_timeout_s}], timeout_total=45)
                    if r_b.get("isolation") == ISO_BWRAP and r_c.get("isolation") == ISO_BWRAP:
                        res_b = (r_b.get("results") or [{}])[0]
                        res_c = (r_c.get("results") or [{}])[0]
                        if res_b.get("stdout") is not None and res_c.get("stdout") is not None:
                            isolation_used = ISO_BWRAP
                            if res_b.get("stdout") != res_c.get("stdout"):
                                return {
                                    "valid": False,
                                    "ok": False,
                                    "lang": l,
                                    "isolation": isolation_used,
                                    "parity_ok": False,
                                    "speedup": 0.0,
                                    "cycle_speedup": 0.0,
                                    "space_time_integral": 0.0,
                                    "log": "Parity divergence caught inside bwrap_ramdisk jail",
                                }
            except Exception:
                pass

        b_ok1, b_out1, _, b_err1 = self._run_capture(cmd_b, dir_b)
        c_ok1, c_out1, _, c_err1 = self._run_capture(cmd_c, dir_c)
        if not b_ok1 or not c_ok1:
            return {
                "valid": False,
                "ok": False,
                "lang": l,
                "parity_ok": False,
                "speedup": 0.0,
                "cycle_speedup": 0.0,
                "space_time_integral": 0.0,
                "log": f"Runtime failure: base={b_err1!r} cand={c_err1!r}",
            }

        b_ok2, b_out2, _, _ = self._run_capture(cmd_b, dir_b)
        c_ok2, c_out2, _, _ = self._run_capture(cmd_c, dir_c)
        b_norm1 = b_out1.replace("\r\n", "\n").strip()
        b_norm2 = b_out2.replace("\r\n", "\n").strip()
        c_norm1 = c_out1.replace("\r\n", "\n").strip()
        c_norm2 = c_out2.replace("\r\n", "\n").strip()

        if not (b_ok2 and c_ok2 and b_norm1 == b_norm2 and c_norm1 == c_norm2):
            return {
                "valid": False,
                "ok": False,
                "lang": l,
                "parity_ok": False,
                "speedup": 0.0,
                "cycle_speedup": 0.0,
                "space_time_integral": 0.0,
                "log": "Non-deterministic stdout across repeated baseline/candidate runs",
            }

        if b_norm1 != c_norm1:
            return {
                "valid": False,
                "ok": False,
                "lang": l,
                "parity_ok": False,
                "speedup": 0.0,
                "cycle_speedup": 0.0,
                "space_time_integral": 0.0,
                "log": f"Stdout parity mismatch: base={b_norm1[:120]!r} != cand={c_norm1[:120]!r}",
            }

        # Interleaved A-B-B-A benchmarking with Win32 HWTelemetry
        base_walls: List[float] = []
        cand_walls: List[float] = []
        base_cycles: List[int] = []
        cand_cycles: List[int] = []
        base_rss: List[float] = []
        cand_rss: List[float] = []
        base_pf: List[int] = []
        cand_pf: List[int] = []

        rounds = max(1, self.reps)
        for r_idx in range(rounds):
            sequence = (("A", cmd_b, dir_b), ("B", cmd_c, dir_c), ("B", cmd_c, dir_c), ("A", cmd_b, dir_b))
            for tag, cmd, cwd in sequence:
                hw: ProcessHWMetrics = HWTelemetry.measure_process_hw(
                    cmd, timeout_s=self.exec_timeout_s, cwd=cwd
                )
                if not hw.ok:
                    return {
                        "valid": False,
                        "ok": False,
                        "lang": l,
                        "parity_ok": True,
                        "speedup": 0.0,
                        "cycle_speedup": 0.0,
                        "space_time_integral": 0.0,
                        "log": f"A-B-B-A measurement error ({tag} round {r_idx}): {hw.error}",
                    }
                if tag == "A":
                    base_walls.append(hw.wall_ms)
                    if hw.cpu_cycles > 0:
                        base_cycles.append(hw.cpu_cycles)
                    base_rss.append(hw.peak_rss_kb)
                    base_pf.append(hw.page_faults)
                else:
                    cand_walls.append(hw.wall_ms)
                    if hw.cpu_cycles > 0:
                        cand_cycles.append(hw.cpu_cycles)
                    cand_rss.append(hw.peak_rss_kb)
                    cand_pf.append(hw.page_faults)

        med_b_wall = statistics.median(base_walls)
        med_c_wall = max(0.001, statistics.median(cand_walls))
        wall_speedup = med_b_wall / med_c_wall

        med_b_cyc = int(statistics.median(base_cycles)) if base_cycles else 0
        med_c_cyc = int(statistics.median(cand_cycles)) if cand_cycles else 0
        cycle_speedup = (
            (med_b_cyc / med_c_cyc)
            if (med_b_cyc > 0 and med_c_cyc > 0)
            else wall_speedup
        )

        med_b_rss = statistics.median(base_rss) if base_rss else 0.0
        med_c_rss = statistics.median(cand_rss) if cand_rss else 0.0
        rss_red_pct = ((med_b_rss - med_c_rss) / med_b_rss * 100.0) if med_b_rss > 0 else 0.0
        med_b_pf = int(statistics.median(base_pf)) if base_pf else 0
        med_c_pf = int(statistics.median(cand_pf)) if cand_pf else 0

        base_sti = max(med_b_wall, 0.001) * max(med_b_rss, 1.0)
        cand_sti = max(med_c_wall, 0.001) * max(med_c_rss, 1.0)
        sti_speedup = base_sti / max(cand_sti, 0.001)

        eff_speedup = max(wall_speedup, cycle_speedup)
        valid = bool(eff_speedup >= thresh and wall_speedup >= 1.01)

        log = (
            f"lang={l} parity=OK | A-B-B-A({rounds}x4) | "
            f"wall={med_b_wall:.2f}ms->{med_c_wall:.2f}ms ({wall_speedup:.2f}x) | "
            f"cycles={med_b_cyc:,}->{med_c_cyc:,} ({cycle_speedup:.2f}x) | "
            f"rss={med_b_rss:.1f}KB->{med_c_rss:.1f}KB ({rss_red_pct:+.1f}%) | "
            f"sti={base_sti:.1f}->{cand_sti:.1f} ({sti_speedup:.2f}x) | "
            f"pf_delta={med_c_pf - med_b_pf:+d}"
        )

        return {
            "valid": valid,
            "ok": valid,
            "lang": l,
            "isolation": isolation_used,
            "parity_ok": True,
            "speedup": round(wall_speedup, 4),
            "wall_speedup": round(wall_speedup, 4),
            "cycle_speedup": round(cycle_speedup, 4),
            "space_time_integral": round(cand_sti, 3),
            "cand_space_time_integral": round(cand_sti, 3),
            "base_space_time_integral": round(base_sti, 3),
            "space_time_speedup": round(sti_speedup, 4),
            "base_median_ms": round(med_b_wall, 3),
            "cand_median_ms": round(med_c_wall, 3),
            "base_median_cycles": med_b_cyc,
            "cand_median_cycles": med_c_cyc,
            "base_peak_rss_kb": round(med_b_rss, 2),
            "cand_peak_rss_kb": round(med_c_rss, 2),
            "rss_reduction_pct": round(rss_red_pct, 2),
            "base_page_faults": med_b_pf,
            "cand_page_faults": med_c_pf,
            "page_fault_delta": med_c_pf - med_b_pf,
            "abba_runs": rounds * 4,
            "stdout_sample": b_norm1[:200],
            "log": log,
        }


class PolyglotOptimizer:
    """
    Unified Polyglot Optimizer for JavaScript (`js`), Go (`go`), Java (`java`), and Ruby (`ruby`):
      - Stage 1.5: `PolyglotBank` (0-token deterministic pattern optimization)
      - Stage 2: Multi-round `TextGrad` feedback loop (`max_rounds=2`) via `AetherMindProposerAgent`
        passing runtime/parity errors & `HWTelemetry` cycle/RSS metrics back to the LLM proposer
      - Verification & Selection: `PolyglotVerifier` + optional `EvaluatorCascade` / `ParetoSpaceTimeSelector`
    """

    def __init__(
        self,
        verifier: Optional[PolyglotVerifier] = None,
        proposer: Optional[Any] = None,
        proxy_url: str = "http://127.0.0.1:8088/v1",
        min_speedup: float = 1.15,
    ) -> None:
        self.verifier = verifier or PolyglotVerifier(min_ratio=min_speedup)
        self.proposer = proposer
        self.proxy_url = proxy_url
        self.min_speedup = float(min_speedup)

    def _llm_endpoint_reachable(self, timeout_s: float = 0.8) -> bool:
        models_url = self.proxy_url.rstrip("/")
        if models_url.endswith("/chat/completions"):
            models_url = models_url[: -len("/chat/completions")] + "/models"
        elif not models_url.endswith("/models"):
            models_url = models_url + "/models"
        try:
            req = urllib.request.Request(models_url, method="GET")
            parsed = urllib.parse.urlparse(models_url)
            if parsed.hostname in ("127.0.0.1", "localhost", "::1"):
                opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
                with opener.open(req, timeout=timeout_s) as resp:
                    return 200 <= resp.status < 300
            with urllib.request.urlopen(req, timeout=timeout_s) as resp:
                return 200 <= resp.status < 300
        except Exception:
            return False

    @staticmethod
    def _build_hw_telemetry_dict(ev: Dict[str, Any]) -> Dict[str, Any]:
        return {
            "base_cpu_cycles": ev.get("base_median_cycles", 0),
            "cand_cpu_cycles": ev.get("cand_median_cycles", 0),
            "cycle_speedup": ev.get("cycle_speedup", 1.0),
            "base_wall_ms": ev.get("base_median_ms", 0.0),
            "cand_wall_ms": ev.get("cand_median_ms", 0.0),
            "wall_speedup": ev.get("wall_speedup", ev.get("speedup", 1.0)),
            "base_peak_rss_kb": ev.get("base_peak_rss_kb", 0.0),
            "cand_peak_rss_kb": ev.get("cand_peak_rss_kb", 0.0),
            "rss_reduction_pct": ev.get("rss_reduction_pct", 0.0),
            "space_time_integral": ev.get("space_time_integral", 0.0),
            "base_space_time_integral": ev.get("base_space_time_integral", 0.0),
            "space_time_speedup": ev.get("space_time_speedup", 1.0),
            "page_fault_delta": ev.get("page_fault_delta", 0),
        }

    @staticmethod
    def _is_novel_candidate(cand: str, seen_codes: List[str], lang: str) -> bool:
        if not cand or cand in seen_codes:
            return False
        judge_cls = ASTNoveltyJudge
        if judge_cls is None:
            try:
                from evolver_cascade import ASTNoveltyJudge as _LateJudge

                judge_cls = _LateJudge
            except ImportError:
                judge_cls = None
        if judge_cls is not None and seen_codes:
            try:
                novel, _ = judge_cls().is_novel(cand, seen_codes, lang=lang, min_distance=0.05)
                return bool(novel)
            except Exception:
                pass
        norm = re.sub(r"\s+", " ", cand).strip()
        return all(re.sub(r"\s+", " ", s).strip() != norm for s in seen_codes)

    @staticmethod
    def _select_pareto_best(records: List[Dict[str, Any]]) -> Dict[str, Any]:
        if len(records) == 1:
            return records[0]
        selector_cls = ParetoSpaceTimeSelector
        if selector_cls is None:
            try:
                from evolver_cascade import ParetoSpaceTimeSelector as _LateSelector

                selector_cls = _LateSelector
            except ImportError:
                selector_cls = None

        if selector_cls is not None:
            try:
                selector = selector_cls()
                enriched = [
                    {
                        **r,
                        "candidate_id": r.get("strategy", f"cand_{idx}"),
                        "valid": bool(r.get("ev", {}).get("valid", True)),
                        "speedup": float(r.get("ev", {}).get("speedup", 1.0)),
                    }
                    for idx, r in enumerate(records)
                ]
                winner = selector.select_best(enriched)
                if isinstance(winner, dict) and "ev" in winner:
                    return winner
                if winner is not None and hasattr(winner, "metadata"):
                    meta = getattr(winner, "metadata", {}) or {}
                    if "ev" in meta:
                        for r in records:
                            if r.get("strategy") == getattr(winner, "candidate_id", None) or r.get("code") == getattr(winner, "code", None):
                                return r
                        return {
                            "strategy": getattr(winner, "candidate_id", "pareto_winner"),
                            "code": getattr(winner, "code", records[0]["code"]),
                            "wall_ms": getattr(winner, "wall_ms", 0.0),
                            "peak_rss_kb": getattr(winner, "peak_rss_kb", 0.0),
                            "cpu_cycles": getattr(winner, "cpu_cycles", 0),
                            "space_time_integral": getattr(winner, "space_time_integral", 0.0),
                            "ev": meta["ev"],
                        }
            except Exception:
                pass

        return max(
            records,
            key=lambda r: (
                r["ev"].get("space_time_speedup", 1.0),
                max(r["ev"].get("speedup", 1.0), r["ev"].get("cycle_speedup", 1.0)),
                -r.get("space_time_integral", float("inf")),
            ),
        )

    @staticmethod
    def _build_textgrad_feedback(
        lang: str,
        attempts: List[Tuple[str, str, Dict[str, Any]]],
        min_speedup: float,
    ) -> str:
        lines: List[str] = [
            "<OBJECTIVE_FUNCTION>",
            f"Optimize the {lang.upper()} program to achieve >= {min_speedup:.2f}x speedup and minimize "
            "Pareto Space-Time Integral (wall_ms * peak_rss_kb) while preserving EXACT stdout output.",
            "</OBJECTIVE_FUNCTION>",
            "<FEEDBACK>",
        ]
        for strat, cand, ev in attempts[-3:]:
            snippet = (cand or "").strip()[:400]
            lines.append(
                f"Attempt `{strat}` failed/suboptimal: parity_ok={ev.get('parity_ok')}, "
                f"speedup={ev.get('speedup', 0.0)}x, cycle_speedup={ev.get('cycle_speedup', 0.0)}x, "
                f"wall_ms={ev.get('cand_median_ms', 'n/a')}, peak_rss_kb={ev.get('cand_peak_rss_kb', 'n/a')}, "
                f"space_time_integral={ev.get('space_time_integral', 'n/a')}."
            )
            lines.append(f"Verifier diagnostic: {ev.get('log', '')}")
            if snippet:
                lines.append(f"Previous snippet:\n{snippet}")
        lines.append(
            "Fix any syntax/runtime/stdout-parity errors above and eliminate algorithmic bottlenecks "
            "(e.g. O(N^2)->O(N) or O(N)->O(1), preallocation, zero-copy/builder)."
        )
        lines.append("</FEEDBACK>")
        return "\n".join(lines)

    def _propose_via_aethermind(
        self,
        code: str,
        lang: str,
        feedback_context: str = "",
        round_idx: int = 0,
    ) -> Tuple[List[Tuple[str, str]], int]:
        if self.proposer is None:
            if not self._llm_endpoint_reachable():
                return [], 0
            try:
                from aethermind_adapter import AetherMindProposerAgent

                self.proposer = AetherMindProposerAgent(base_url=self.proxy_url)
            except Exception:
                return [], 0

        toks_before = int(getattr(self.proposer, "tokens_used", 0))
        fence = {"js": "javascript", "go": "go", "java": "java", "ruby": "ruby"}.get(lang, lang)
        sys_prompt = (
            f"You are AetherMind Polyglot Code Optimizer ({fence.upper()}).\n"
            "Optimize algorithmic complexity (e.g. O(N)->O(1), StringBuilder/strings.Builder/Array.join, "
            "Set/Map lookup, preallocation) while preserving EXACT stdout output.\n"
            f"Return ONLY the complete runnable {fence.upper()} code inside ```{fence} ... ```."
        )
        fb_block = f"\n\n{feedback_context}\n" if feedback_context else ""
        usr_prompt = (
            f"Optimize this {fence.upper()} program (round {round_idx + 1}) for maximum CPU-cycle and memory efficiency "
            f"with identical stdout:{fb_block}\n```{fence}\n{code}\n```"
        )

        cands: List[Tuple[str, str]] = []
        if hasattr(self.proposer, "_call_aethermind_llm"):
            temps = (0.2, 0.5) if round_idx == 0 else (0.15, 0.35)
            for temp in temps:
                cand = self.proposer._call_aethermind_llm(sys_prompt, usr_prompt, temp)
                if cand and cand.strip() != code.strip():
                    cands.append((f"aethermind_llm_r{round_idx + 1}_t{temp}", cand))
        elif hasattr(self.proposer, "propose_parallel_candidates"):
            try:
                cands.extend(self.proposer.propose_parallel_candidates(code, lang=lang, feedback=feedback_context))
            except TypeError:
                cands.extend(self.proposer.propose_parallel_candidates(code, lang=lang))

        toks_after = int(getattr(self.proposer, "tokens_used", toks_before))
        return cands, max(0, toks_after - toks_before)

    def optimize(
        self,
        code: str,
        lang: str,
        use_llm: bool = True,
        min_speedup: Optional[float] = None,
        target_file: Optional[str] = None,
        max_rounds: int = 2,
    ) -> Dict[str, Any]:
        """
        Runs Stage 1.5 (`PolyglotBank` 0-token) and Stage 2 multi-round `TextGrad` loop
        (`max_rounds=2`) with deterministic A-B-B-A + Win32 cycle verification and
        optional `EvaluatorCascade` / `ParetoSpaceTimeSelector` selection.
        """
        l = normalize_polyglot_lang(lang)
        thresh = self.min_speedup if min_speedup is None else float(min_speedup)
        if l not in ("js", "go", "java", "ruby"):
            return {
                "ok": False,
                "lang": l,
                "stage": "none",
                "strategy": "",
                "speedup": 1.0,
                "cycle_speedup": 1.0,
                "space_time_integral": 0.0,
                "tokens_used": 0,
                "optimized_code": code,
                "hw_telemetry": {},
                "verifier_log": f"Unsupported polyglot language: {lang}",
            }

        if l == "ruby" and not (self.verifier.runtimes.get("ruby") or shutil.which("ruby")):
            return {
                "ok": False,
                "lang": "ruby",
                "stage": "runtime_missing",
                "detail": "ruby binary not found",
                "strategy": "",
                "speedup": 1.0,
                "cycle_speedup": 1.0,
                "space_time_integral": 0.0,
                "tokens_used": 0,
                "optimized_code": code,
                "hw_telemetry": {},
                "verifier_log": "ruby binary not found",
            }

        # Stage 1.5: PolyglotBank (0 tokens)
        valid_records: List[Dict[str, Any]] = []
        seen_cands: List[str] = [code]
        last_log = ""

        for name, cand in PolyglotBank.propose(code, lang=l):
            if not self._is_novel_candidate(cand, seen_cands, l):
                continue
            seen_cands.append(cand)
            ev = self.verifier.evaluate(code, cand, lang=l, min_ratio=thresh)
            last_log = ev.get("log", "")
            if ev.get("valid"):
                valid_records.append(
                    {
                        "strategy": f"bank:{name}",
                        "code": cand,
                        "wall_ms": ev.get("cand_median_ms", 0.0),
                        "peak_rss_kb": ev.get("cand_peak_rss_kb", 0.0),
                        "cpu_cycles": ev.get("cand_median_cycles", 0),
                        "space_time_integral": ev.get("space_time_integral", 0.0),
                        "ev": ev,
                    }
                )

        if valid_records:
            winner = self._select_pareto_best(valid_records)
            best_ev = winner["ev"]
            return {
                "ok": True,
                "lang": l,
                "stage": "polyglot_bank",
                "strategy": winner["strategy"],
                "speedup": best_ev["speedup"],
                "cycle_speedup": best_ev["cycle_speedup"],
                "space_time_integral": best_ev["space_time_integral"],
                "tokens_used": 0,
                "rounds_run": 0,
                "optimized_code": winner["code"],
                "hw_telemetry": self._build_hw_telemetry_dict(best_ev),
                "verifier_log": best_ev["log"],
            }

        # Stage 2: Multi-round TextGrad LLM feedback loop (max_rounds=2)
        tokens_used = 0
        rounds_run = 0
        if use_llm:
            feedback_context = ""
            attempts: List[Tuple[str, str, Dict[str, Any]]] = []
            for round_idx in range(max(1, int(max_rounds))):
                llm_cands, r_tokens = self._propose_via_aethermind(
                    code,
                    l,
                    feedback_context=feedback_context,
                    round_idx=round_idx,
                )
                tokens_used += r_tokens
                if not llm_cands:
                    break
                rounds_run = round_idx + 1

                round_valid: List[Dict[str, Any]] = []
                for strat, cand in llm_cands:
                    if not self._is_novel_candidate(cand, seen_cands, l):
                        continue
                    seen_cands.append(cand)
                    ev = self.verifier.evaluate(code, cand, lang=l, min_ratio=thresh)
                    last_log = ev.get("log", "")
                    if ev.get("valid"):
                        round_valid.append(
                            {
                                "strategy": strat,
                                "code": cand,
                                "wall_ms": ev.get("cand_median_ms", 0.0),
                                "peak_rss_kb": ev.get("cand_peak_rss_kb", 0.0),
                                "cpu_cycles": ev.get("cand_median_cycles", 0),
                                "space_time_integral": ev.get("space_time_integral", 0.0),
                                "ev": ev,
                            }
                        )
                    else:
                        attempts.append((strat, cand, ev))

                if round_valid:
                    winner = self._select_pareto_best(round_valid)
                    best_ev = winner["ev"]
                    return {
                        "ok": True,
                        "lang": l,
                        "stage": "aethermind_polyglot_llm",
                        "strategy": winner["strategy"],
                        "speedup": best_ev["speedup"],
                        "cycle_speedup": best_ev["cycle_speedup"],
                        "space_time_integral": best_ev["space_time_integral"],
                        "tokens_used": tokens_used,
                        "rounds_run": rounds_run,
                        "optimized_code": winner["code"],
                        "hw_telemetry": self._build_hw_telemetry_dict(best_ev),
                        "verifier_log": best_ev["log"],
                    }

                if attempts:
                    feedback_context = self._build_textgrad_feedback(l, attempts, thresh)

        return {
            "ok": False,
            "lang": l,
            "stage": "none",
            "strategy": "",
            "speedup": 1.0,
            "cycle_speedup": 1.0,
            "space_time_integral": 0.0,
            "tokens_used": tokens_used,
            "rounds_run": rounds_run,
            "optimized_code": code,
            "hw_telemetry": {},
            "verifier_log": last_log or "No candidate exceeded min_speedup with exact stdout parity.",
        }


if __name__ == "__main__":
    print("=" * 78)
    print("POLYGLOT OPTIMIZATION & A-B-B-A HARDWARE VERIFICATION SELF-TEST (JS/GO/JAVA)")
    print("=" * 78)

    runtimes = resolve_polyglot_runtimes()
    print(f"[Runtimes] {json.dumps(runtimes)}")
    assert runtimes["node"], "Node.js runtime missing"
    assert runtimes["go"], "Go compiler missing"
    assert runtimes["javac"] and runtimes["java"], "JDK javac/java missing"

    optimizer = PolyglotOptimizer(
        verifier=PolyglotVerifier(reps=2, cheap_pairs=2, min_ratio=1.15),
        min_speedup=1.15,
    )

    # 1. JavaScript (Node.js): O(N) sum-of-squares loop -> O(1) BigInt-safe closed-form
    JS_SLOW = (
        "function solve() {\n"
        "    let total = 0;\n"
        "    for (let i = 1; i < 80000000; i++) {\n"
        "        total += i;\n"
        "    }\n"
        "    return total;\n"
        "}\n"
        "console.log(solve());\n"
    )
    res_js = optimizer.optimize(JS_SLOW, lang="js", use_llm=False)
    print(f"[JS]   {res_js['stage']} | {res_js['strategy']} | tokens={res_js['tokens_used']} | {res_js['verifier_log']}")
    assert res_js["ok"] is True, f"JS optimize failed: {res_js}"
    assert res_js["tokens_used"] == 0
    assert res_js["speedup"] > 1.25 or res_js["cycle_speedup"] > 1.25, res_js

    # Also test JS string concatenation -> Array.join (verify PolyglotBank + Verifier)
    JS_STR_SLOW = (
        "let out = \"\";\n"
        "for (let i = 0; i < 200000; i++) {\n"
        "    out += \"ab\";\n"
        "}\n"
        "console.log(out.length);\n"
    )
    js_str_cands = PolyglotBank.propose(JS_STR_SLOW, lang="js")
    assert any(name == "js_string_builder" for name, _ in js_str_cands), "Missing js_string_builder"

    # 2. Go: O(N) string concatenation -> strings.Builder (also tests arithmetic O(N)->O(1))
    GO_SLOW = (
        "package main\n"
        "import \"fmt\"\n"
        "func main() {\n"
        "    var acc int64 = 0\n"
        "    for i := 0; i < 250000000; i++ {\n"
        "        acc += int64(i)\n"
        "    }\n"
        "    fmt.Println(acc)\n"
        "}\n"
    )
    res_go = optimizer.optimize(GO_SLOW, lang="go", use_llm=False)
    print(f"[Go]   {res_go['stage']} | {res_go['strategy']} | tokens={res_go['tokens_used']} | {res_go['verifier_log']}")
    assert res_go["ok"] is True, f"Go optimize failed: {res_go}"
    assert res_go["tokens_used"] == 0
    assert res_go["speedup"] > 1.25 or res_go["cycle_speedup"] > 1.25, res_go

    GO_STR_SLOW = (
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
    res_go_str = optimizer.optimize(GO_STR_SLOW, lang="go", use_llm=False)
    print(f"[Go-S] {res_go_str['stage']} | {res_go_str['strategy']} | tokens={res_go_str['tokens_used']} | {res_go_str['verifier_log']}")
    assert res_go_str["ok"] is True, f"Go string builder optimize failed: {res_go_str}"
    assert res_go_str["cycle_speedup"] > 2.0 or res_go_str["speedup"] > 2.0, res_go_str

    # 3. Java: O(N) string concatenation -> StringBuilder & O(N) loop -> O(1)
    JAVA_STR_SLOW = (
        "public class PolyBench {\n"
        "    public static void main(String[] args) {\n"
        "        String s = \"\";\n"
        "        for (int i = 0; i < 45000; i++) {\n"
        "            s += \"a\";\n"
        "        }\n"
        "        System.out.println(s.length());\n"
        "    }\n"
        "}\n"
    )
    res_java_str = optimizer.optimize(JAVA_STR_SLOW, lang="java", use_llm=False)
    print(f"[Java-S] {res_java_str['stage']} | {res_java_str['strategy']} | tokens={res_java_str['tokens_used']} | {res_java_str['verifier_log']}")
    assert res_java_str["ok"] is True, f"Java StringBuilder optimize failed: {res_java_str}"
    assert res_java_str["cycle_speedup"] > 1.5 or res_java_str["speedup"] > 1.5, res_java_str

    JAVA_AP_SLOW = (
        "public class SumBench {\n"
        "    public static void main(String[] args) {\n"
        "        long total = 0;\n"
        "        for (long i = 1; i <= 300000000; i++) {\n"
        "            total += i;\n"
        "        }\n"
        "        System.out.println(total);\n"
        "    }\n"
        "}\n"
    )
    res_java_ap = optimizer.optimize(JAVA_AP_SLOW, lang="java", use_llm=False)
    print(f"[Java-AP] {res_java_ap['stage']} | {res_java_ap['strategy']} | tokens={res_java_ap['tokens_used']} | {res_java_ap['verifier_log']}")
    assert res_java_ap["ok"] is True, f"Java AP optimize failed: {res_java_ap}"
    assert res_js["space_time_integral"] > 0.0 and res_go["space_time_integral"] > 0.0
    assert res_java_str["space_time_integral"] > 0.0

    # 4. Ruby normalization, PolyglotBank templates, and honest runtime check
    assert normalize_polyglot_lang("rb") == "ruby"
    RUBY_AP = "total = 0\n(0...100000).each { |i| total += i }\nputs total\n"
    RUBY_STR = "s = \"\"\n10000.times do |i|\n  s += \"a\"\nend\nputs s.length\n"
    rb_cands = PolyglotBank.propose(RUBY_AP, lang="rb")
    rb_str_cands = PolyglotBank.propose(RUBY_STR, lang="ruby")
    assert any(n == "ruby_arithmetic_progression" for n, _ in rb_cands), rb_cands
    assert any(n == "ruby_string_builder" for n, _ in rb_str_cands), rb_str_cands
    res_ruby = optimizer.optimize(RUBY_AP, lang="ruby", use_llm=False)
    print(f"[Ruby] {json.dumps({k: res_ruby.get(k) for k in ('ok', 'lang', 'stage', 'detail')})}")
    if not runtimes.get("ruby"):
        assert res_ruby["ok"] is False and res_ruby["stage"] == "runtime_missing"
        assert res_ruby["detail"] == "ruby binary not found"

    # 5. Multi-round TextGrad feedback loop (mock proposer repaired on round 2 using HW/parity feedback)
    JS_CUSTOM_SLOW = (
        "function calc(n) {\n"
        "    let s = 0;\n"
        "    for (let k = 0; k < n; k++) s += (k * 2 + 1);\n"
        "    return s;\n"
        "}\n"
        "console.log(calc(50000000));\n"
    )
    class _TwoRoundTextGradProposer:
        def __init__(self) -> None:
            self.tokens_used = 0
            self.feedbacks: List[str] = []

        def _call_aethermind_llm(self, sys_prompt: str, usr_prompt: str, temp: float) -> str:
            self.tokens_used += 25
            if "<FEEDBACK>" not in usr_prompt:
                # Round 1: off-by-one bug -> triggers parity failure + TextGrad feedback
                return "console.log(50000000 * 50000000 + 1);\n"
            self.feedbacks.append(usr_prompt)
            # Round 2: fixes parity -> O(1) exact answer
            return "console.log(50000000 * 50000000);\n"

    tg_proposer = _TwoRoundTextGradProposer()
    tg_opt = PolyglotOptimizer(
        verifier=PolyglotVerifier(reps=2, cheap_pairs=2, min_ratio=1.15),
        proposer=tg_proposer,
        min_speedup=1.15,
    )
    res_tg = tg_opt.optimize(JS_CUSTOM_SLOW, lang="js", use_llm=True, max_rounds=2)
    print(
        f"[TextGrad-JS] ok={res_tg['ok']} | rounds={res_tg['rounds_run']} | "
        f"sti={res_tg['space_time_integral']} | {res_tg['verifier_log']}"
    )
    assert res_tg["ok"] is True and res_tg["rounds_run"] == 2, res_tg
    assert len(tg_proposer.feedbacks) >= 1 and "Stdout parity mismatch" in tg_proposer.feedbacks[0]

    print("\n[PASS] All JS, Go, Java, Ruby & Multi-Round TextGrad Pareto Space-Time checks verified.")
