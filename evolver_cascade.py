#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
SOTA v5 Frontier 1: OpenEvolve-style SEARCH/REPLACE Diffs, Evaluator Cascade,
AST Novelty Judge & Space-Time Pareto Selector (`evolver_cascade.py`).

100% Python stdlib + local ForgeCore integration (`semantic_invariants`,
`hw_telemetry`, `orchestrator`, `formal_verifier`).

Components:
  1. `DiffSearchReplaceEngine`:
     - Parses and applies multi-hunk `<<<<<<< SEARCH ... ======= ... >>>>>>> REPLACE`
       patches across single or multi-file Python/C/C++/JS/Go/Java sources with
       progressive matching tolerance (exact -> trailing-whitespace -> indentation).
     - Performs atomic syntax validation (`ast.parse` for Python; balanced
       delimiters/strings/comments for C-like languages) and rolls back cleanly
       if any hunk fails to match or produces invalid syntax.
  2. `ASTNoveltyJudge`:
     - Extracts a normalized structural AST hash (stripping comments, docstrings,
       and alpha-renaming local variables/parameters for Python; normalized
       token/brace skeleton for C/C++/JS/Go/Java) and node-type n-gram multiset
       Jaccard distance, rejecting structural clones in <1ms.
  3. `ParetoSpaceTimeSelector`:
     - Computes EffiBench-X `space_time_integral = max(wall_ms, 0.001) * max(peak_rss_kb, 1.0)`
       alongside `wall_ms` and `cpu_cycles`, and extracts the non-dominated Pareto
       frontier + optimal balanced winner.
  4. `EvaluatorCascade`:
     - 3-stage verification cascade:
         Stage 0: Syntax + `ASTNoveltyJudge` + `InvariantContract` + `SecurityWatchdog`
         Stage 1: Fast isolated property/smoke check on small input
         Stage 2: Full `DeterministicVerifier` A-B-B-A + `HWTelemetry.compare_python_hw`
                  + `ParetoSpaceTimeSelector`
       Tracks `pruned_at_stage` statistics across evaluations.
"""

from __future__ import annotations

import ast
from collections import Counter
from dataclasses import dataclass, field
import hashlib
import json
import os
import re
import subprocess
import sys
import tempfile
import textwrap
import time
from typing import Any, Callable, Dict, List, Optional, Sequence, Set, Tuple, Union

_HERE = os.path.dirname(os.path.abspath(__file__))
if _HERE not in sys.path:
    sys.path.insert(0, _HERE)

from formal_verifier import PropertyFuzzer  # noqa: E402
from hw_telemetry import HWTelemetry  # noqa: E402
from orchestrator import DeterministicVerifier, ImmutableManifest, SecurityWatchdog  # noqa: E402
from semantic_invariants import InvariantContract, SemanticFlowAnalyzer  # noqa: E402


# =====================================================================
# 1. OpenEvolve-style Multi-Hunk Atomic SEARCH/REPLACE Diff Engine
# =====================================================================

_SEARCH_MARKER_RE = re.compile(r"^\s*<<<<<<<\s*SEARCH(?:\s+(.+?))?\s*$")
_DIVIDER_MARKER_RE = re.compile(r"^\s*=======\s*$")
_REPLACE_MARKER_RE = re.compile(r"^\s*>>>>>>>\s*REPLACE\s*$")
_FILE_HEADER_RE = re.compile(
    r"^\s*(?:###\s*|//\s*|#\s*|\*\*)?(?:FILE|File|Path)\s*:\s*([^\s*`'\"]+)(?:\*\*)?\s*$"
)
_BARE_FILENAME_RE = re.compile(
    r"^\s*[`'\"]?([A-Za-z0-9_./\\-]+\.(?:py|c|cc|cpp|cxx|h|hpp|js|mjs|cjs|ts|go|java))[`'\"]?:?\s*$"
)

_EXT_TO_LANG: Dict[str, str] = {
    ".py": "python",
    ".c": "c",
    ".h": "c",
    ".cc": "cpp",
    ".cpp": "cpp",
    ".cxx": "cpp",
    ".hpp": "cpp",
    ".js": "js",
    ".mjs": "js",
    ".cjs": "js",
    ".ts": "js",
    ".go": "go",
    ".java": "java",
}


@dataclass
class DiffBlock:
    search: str
    replace: str
    file_path: Optional[str] = None
    hunk_index: int = 0


@dataclass
class DiffApplyResult:
    ok: bool
    applied_hunks: int
    total_hunks: int
    files: Dict[str, str]
    code: str
    rolled_back: bool
    errors: List[str] = field(default_factory=list)
    matched_modes: List[str] = field(default_factory=list)
    modified_files: List[str] = field(default_factory=list)


class DiffSearchReplaceEngine:
    """
    Applies multi-hunk SEARCH/REPLACE patches atomically with progressive
    whitespace/indentation tolerance and syntax-validated rollback.
    """

    @staticmethod
    def infer_lang(file_path: Optional[str], default_lang: str = "python") -> str:
        if file_path:
            _, ext = os.path.splitext(file_path.strip().lower())
            if ext in _EXT_TO_LANG:
                return _EXT_TO_LANG[ext]
        return (default_lang or "python").lower()

    @staticmethod
    def validate_syntax(code: str, lang: str = "python") -> Tuple[bool, Optional[str]]:
        norm_lang = (lang or "python").lower()
        if norm_lang in ("python", "python3", "py"):
            try:
                ast.parse(code)
                return True, None
            except SyntaxError as exc:
                return False, f"Python SyntaxError at line {exc.lineno}: {exc.msg}"

        # C / C++ / JS / TS / Go / Java structural lexical + delimiter check
        supports_backtick = norm_lang in ("js", "javascript", "ts", "typescript", "go")
        stack: List[Tuple[str, int]] = []
        pairs = {")": "(", "}": "{", "]": "["}
        i = 0
        n = len(code)
        line = 1
        while i < n:
            ch = code[i]
            nxt = code[i + 1] if i + 1 < n else ""
            if ch == "\n":
                line += 1
                i += 1
                continue
            # Line comment
            if ch == "/" and nxt == "/":
                i += 2
                while i < n and code[i] != "\n":
                    i += 1
                continue
            # Block comment
            if ch == "/" and nxt == "*":
                start_line = line
                i += 2
                closed = False
                while i < n:
                    if code[i] == "\n":
                        line += 1
                    elif code[i] == "*" and i + 1 < n and code[i + 1] == "/":
                        i += 2
                        closed = True
                        break
                    i += 1
                if not closed:
                    return False, f"Unclosed block comment starting at line {start_line}"
                continue
            # String / char / backtick literals
            if ch in ('"', "'") or (supports_backtick and ch == "`"):
                quote = ch
                start_line = line
                i += 1
                closed = False
                while i < n:
                    c = code[i]
                    if c == "\n":
                        if quote != "`":
                            return False, f"Unterminated {quote} literal at line {start_line}"
                        line += 1
                    elif c == "\\" and not (quote == "`" and norm_lang == "go"):
                        i += 2
                        continue
                    elif c == quote:
                        i += 1
                        closed = True
                        break
                    i += 1
                if not closed:
                    return False, f"Unterminated {quote} literal starting at line {start_line}"
                continue

            if ch in "({[":
                stack.append((ch, line))
            elif ch in ")}]":
                if not stack or stack[-1][0] != pairs[ch]:
                    return False, f"Unmatched closing '{ch}' at line {line}"
                stack.pop()
            i += 1

        if stack:
            opener, open_line = stack[-1]
            return False, f"Unclosed '{opener}' from line {open_line}"
        return True, None

    @classmethod
    def _parse_diff_blocks_internal(cls, text: str) -> Tuple[List[DiffBlock], List[str]]:
        blocks: List[DiffBlock] = []
        errors: List[str] = []
        lines = text.replace("\r\n", "\n").split("\n")

        state = "OUTSIDE"
        pending_file: Optional[str] = None
        cur_file: Optional[str] = None
        search_lines: List[str] = []
        replace_lines: List[str] = []

        for idx, raw_line in enumerate(lines, start=1):
            if state == "OUTSIDE":
                m_search = _SEARCH_MARKER_RE.match(raw_line)
                if m_search:
                    inline_arg = (m_search.group(1) or "").strip()
                    if inline_arg.startswith("file="):
                        inline_arg = inline_arg[5:].strip()
                    cur_file = inline_arg or pending_file
                    pending_file = None
                    search_lines = []
                    replace_lines = []
                    state = "IN_SEARCH"
                    continue

                m_hdr = _FILE_HEADER_RE.match(raw_line)
                if m_hdr:
                    pending_file = m_hdr.group(1).strip()
                    continue

                m_bare = _BARE_FILENAME_RE.match(raw_line)
                if m_bare:
                    pending_file = m_bare.group(1).strip()
                    continue

                if raw_line.strip().startswith("--- "):
                    cand = raw_line.strip()[4:].strip()
                    if cand and not cand.startswith("-"):
                        pending_file = cand
                        continue

                if raw_line.strip() and not raw_line.strip().startswith("```"):
                    # Keep pending_file only across blank lines or markdown fences
                    pending_file = None
            elif state == "IN_SEARCH":
                if _DIVIDER_MARKER_RE.match(raw_line):
                    state = "IN_REPLACE"
                elif _SEARCH_MARKER_RE.match(raw_line):
                    errors.append(f"Line {idx}: nested <<<<<<< SEARCH before =======")
                    search_lines = []
                else:
                    search_lines.append(raw_line)
            elif state == "IN_REPLACE":
                if _REPLACE_MARKER_RE.match(raw_line):
                    blocks.append(
                        DiffBlock(
                            search="\n".join(search_lines),
                            replace="\n".join(replace_lines),
                            file_path=cur_file,
                            hunk_index=len(blocks),
                        )
                    )
                    state = "OUTSIDE"
                    cur_file = None
                elif _SEARCH_MARKER_RE.match(raw_line):
                    errors.append(f"Line {idx}: missing >>>>>>> REPLACE before next <<<<<<< SEARCH")
                    state = "IN_SEARCH"
                    search_lines = []
                    replace_lines = []
                else:
                    replace_lines.append(raw_line)

        if state != "OUTSIDE":
            errors.append(f"Unclosed SEARCH/REPLACE block (ended in state {state})")
        return blocks, errors

    @classmethod
    def parse_diff_blocks(cls, text: str) -> List[DiffBlock]:
        blocks, _ = cls._parse_diff_blocks_internal(text)
        return blocks

    @staticmethod
    def _leading_ws(line: str) -> str:
        return line[: len(line) - len(line.lstrip(" \t"))]

    @classmethod
    def _reindent_replace(
        cls,
        replace_text: str,
        search_lines: List[str],
        matched_lines: List[str],
    ) -> str:
        if not replace_text:
            return ""
        search_base = next((cls._leading_ws(l) for l in search_lines if l.strip()), "")
        target_base = next((cls._leading_ws(l) for l in matched_lines if l.strip()), "")

        r_lines = replace_text.split("\n")
        non_empty = [l for l in r_lines if l.strip()]
        if non_empty and all(l.startswith(search_base) for l in non_empty):
            out = [
                (target_base + l[len(search_base) :]) if l.strip() else ""
                for l in r_lines
            ]
        else:
            dedented = textwrap.dedent(replace_text).split("\n")
            out = [(target_base + l) if l.strip() else "" for l in dedented]
        return "\n".join(out)

    @classmethod
    def _apply_single_hunk(cls, content: str, block: DiffBlock) -> Tuple[bool, str, str, Optional[str]]:
        norm_content = content.replace("\r\n", "\n")
        norm_search = block.search.replace("\r\n", "\n")
        norm_replace = block.replace.replace("\r\n", "\n")

        if norm_search == "":
            if norm_content == "":
                return True, norm_replace, "exact_empty", None
            return False, content, "", f"Hunk {block.hunk_index}: empty SEARCH block on non-empty file"

        # 1. Exact substring match
        if norm_search in norm_content:
            updated = norm_content.replace(norm_search, norm_replace, 1)
            return True, updated, "exact", None

        # 2. Trailing-whitespace-tolerant line window match
        had_trailing_nl = norm_content.endswith("\n")
        c_lines = norm_content[:-1].split("\n") if had_trailing_nl else norm_content.split("\n")
        s_lines = norm_search.split("\n")
        m = len(s_lines)

        if m <= len(c_lines):
            s_rstrip = [l.rstrip() for l in s_lines]
            for start in range(len(c_lines) - m + 1):
                window = c_lines[start : start + m]
                if [l.rstrip() for l in window] == s_rstrip:
                    r_lines = norm_replace.split("\n") if norm_replace != "" else []
                    new_lines = c_lines[:start] + r_lines + c_lines[start + m :]
                    updated = "\n".join(new_lines) + ("\n" if had_trailing_nl else "")
                    return True, updated, "rstrip", None

            # 3. Indentation-tolerant line window match (relative indent or stripped)
            s_dedent = textwrap.dedent(norm_search).split("\n")
            s_dedent_r = [l.rstrip() for l in s_dedent]
            for start in range(len(c_lines) - m + 1):
                window = c_lines[start : start + m]
                w_dedent = textwrap.dedent("\n".join(window)).split("\n")
                if [l.rstrip() for l in w_dedent] == s_dedent_r:
                    reindented = cls._reindent_replace(norm_replace, s_lines, window)
                    r_lines = reindented.split("\n") if reindented != "" else []
                    new_lines = c_lines[:start] + r_lines + c_lines[start + m :]
                    updated = "\n".join(new_lines) + ("\n" if had_trailing_nl else "")
                    return True, updated, "indent_relative", None

            s_stripped = [l.strip() for l in s_lines]
            if any(s_stripped):
                for start in range(len(c_lines) - m + 1):
                    window = c_lines[start : start + m]
                    if [l.strip() for l in window] == s_stripped:
                        reindented = cls._reindent_replace(norm_replace, s_lines, window)
                        r_lines = reindented.split("\n") if reindented != "" else []
                        new_lines = c_lines[:start] + r_lines + c_lines[start + m :]
                        updated = "\n".join(new_lines) + ("\n" if had_trailing_nl else "")
                        return True, updated, "indent_strip", None

        preview = norm_search.splitlines()[0][:60] if norm_search.splitlines() else ""
        return False, content, "", f"Hunk {block.hunk_index}: SEARCH block not found ({preview!r})"

    @classmethod
    def _resolve_target_key(
        cls,
        block: DiffBlock,
        working_files: Dict[str, str],
    ) -> Optional[str]:
        if block.file_path:
            if block.file_path in working_files:
                return block.file_path
            norm_req = block.file_path.replace("\\", "/").lstrip("./")
            for k in working_files:
                if k.replace("\\", "/").lstrip("./") == norm_req:
                    return k
            base_req = os.path.basename(norm_req)
            matches = [k for k in working_files if os.path.basename(k.replace("\\", "/")) == base_req]
            if len(matches) == 1:
                return matches[0]
            return None

        if len(working_files) == 1:
            return next(iter(working_files))

        # Auto-locate unique file containing this hunk when file_path was omitted
        cand_keys = []
        for k, src in working_files.items():
            ok, _, _, _ = cls._apply_single_hunk(src, block)
            if ok:
                cand_keys.append(k)
        if len(cand_keys) == 1:
            return cand_keys[0]
        return None

    @classmethod
    def apply_diff(
        cls,
        files_or_code: Union[str, Dict[str, str]],
        diff_text: str,
        lang: str = "python",
    ) -> DiffApplyResult:
        is_single = isinstance(files_or_code, str)
        original_files: Dict[str, str] = (
            {"<main>": files_or_code} if is_single else dict(files_or_code)
        )
        main_key = next(iter(original_files)) if original_files else "<main>"

        blocks, parse_errors = cls._parse_diff_blocks_internal(diff_text or "")
        if parse_errors:
            return DiffApplyResult(
                ok=False,
                applied_hunks=0,
                total_hunks=len(blocks),
                files=dict(original_files),
                code=original_files.get(main_key, ""),
                rolled_back=True,
                errors=parse_errors,
            )
        if not blocks:
            return DiffApplyResult(
                ok=False,
                applied_hunks=0,
                total_hunks=0,
                files=dict(original_files),
                code=original_files.get(main_key, ""),
                rolled_back=False,
                errors=["No SEARCH/REPLACE blocks found in diff_text"],
            )

        working = dict(original_files)
        matched_modes: List[str] = []
        modified_keys: Set[str] = set()

        for block in blocks:
            target_key = cls._resolve_target_key(block, working)
            if target_key is None:
                return DiffApplyResult(
                    ok=False,
                    applied_hunks=0,
                    total_hunks=len(blocks),
                    files=dict(original_files),
                    code=original_files.get(main_key, ""),
                    rolled_back=True,
                    errors=[
                        f"Hunk {block.hunk_index}: could not resolve target file "
                        f"({block.file_path or 'unspecified'})"
                    ],
                )
            ok, updated_src, mode, err = cls._apply_single_hunk(working[target_key], block)
            if not ok:
                return DiffApplyResult(
                    ok=False,
                    applied_hunks=0,
                    total_hunks=len(blocks),
                    files=dict(original_files),
                    code=original_files.get(main_key, ""),
                    rolled_back=True,
                    errors=[err or f"Hunk {block.hunk_index} failed"],
                )
            working[target_key] = updated_src
            matched_modes.append(mode)
            modified_keys.add(target_key)

        # Atomic syntax validation across every modified file
        for key in sorted(modified_keys):
            file_lang = cls.infer_lang(None if key == "<main>" else key, default_lang=lang)
            valid, syn_err = cls.validate_syntax(working[key], lang=file_lang)
            if not valid:
                return DiffApplyResult(
                    ok=False,
                    applied_hunks=0,
                    total_hunks=len(blocks),
                    files=dict(original_files),
                    code=original_files.get(main_key, ""),
                    rolled_back=True,
                    errors=[f"Syntax validation failed for {key}: {syn_err}"],
                )

        return DiffApplyResult(
            ok=True,
            applied_hunks=len(blocks),
            total_hunks=len(blocks),
            files=working,
            code=working.get(main_key, ""),
            rolled_back=False,
            errors=[],
            matched_modes=matched_modes,
            modified_files=sorted(modified_keys),
        )


# =====================================================================
# 2. AST Novelty Judge (Structural Clone Rejection in <1ms)
# =====================================================================

_PY_PRESERVED_NAMES: Set[str] = {
    "abs", "all", "any", "ascii", "bin", "bool", "bytearray", "bytes", "callable",
    "chr", "classmethod", "complex", "dict", "dir", "divmod", "enumerate", "filter",
    "float", "format", "frozenset", "hasattr", "hash", "hex", "id", "int",
    "isinstance", "issubclass", "iter", "len", "list", "map", "max", "min", "next",
    "object", "oct", "ord", "pow", "print", "property", "range", "repr", "reversed",
    "round", "set", "slice", "sorted", "staticmethod", "str", "sum", "super",
    "tuple", "type", "zip", "True", "False", "None", "Exception", "ValueError",
    "TypeError", "IndexError", "KeyError", "RuntimeError", "StopIteration",
    "math", "itertools", "functools", "collections", "heapq", "bisect", "array",
}

_CLIKE_KEYWORDS: Set[str] = {
    "if", "else", "for", "while", "do", "switch", "case", "default", "break",
    "continue", "return", "goto", "struct", "class", "enum", "union", "typedef",
    "namespace", "using", "template", "typename", "public", "private", "protected",
    "static", "const", "constexpr", "inline", "virtual", "override", "final",
    "void", "bool", "char", "short", "int", "long", "float", "double", "signed",
    "unsigned", "auto", "var", "let", "function", "async", "await", "export",
    "import", "from", "package", "func", "defer", "go", "select", "chan", "map",
    "range", "interface", "implements", "extends", "new", "delete", "try", "catch",
    "finally", "throw", "throws", "true", "false", "null", "nullptr", "nil",
    "size_t", "uint64_t", "int64_t", "uint32_t", "int32_t", "std", "vector",
    "string", "include", "define", "sizeof",
}

_CLIKE_TOKEN_RE = re.compile(
    r"//[^\n]*|/\*.*?\*/"
    r'|"(?:\\.|[^"\\])*"'
    r"|'(?:\\.|[^'\\])*'"
    r"|`(?:\\.|[^`\\])*`"
    r"|\b\d+(?:\.\d+)?(?:[eE][+-]?\d+)?[uUlLfF]*\b"
    r"|\b[A-Za-z_][A-Za-z0-9_]*\b"
    r"|<<=|>>=|===|!==|==|!=|<=|>=|&&|\|\||<<|>>|->|::|\+\+|--|\+=|-=|\*=|/=|%=|&=|\|=|\^=|=>"
    r"|[{}()\[\];,.:+\-*/%<>=!&|^~?#@]",
    re.DOTALL,
)


class ASTNoveltyJudge:
    """
    Normalizes Python ASTs (stripping comments/docstrings/local variable names)
    and C-like token/brace skeletons, then measures structural clone equality
    and node-type n-gram multiset Jaccard distance.
    """

    def __init__(self, max_cache: int = 2048):
        self._cache: Dict[Tuple[str, str], Tuple[str, Counter]] = {}
        self._max_cache = max(64, int(max_cache))

    @staticmethod
    def _is_docstring(stmt: ast.AST) -> bool:
        return (
            isinstance(stmt, ast.Expr)
            and isinstance(stmt.value, ast.Constant)
            and isinstance(stmt.value.value, str)
        )

    @classmethod
    def _extract_python_signature(cls, code: str) -> Tuple[str, Counter]:
        tree = ast.parse(code)
        var_map: Dict[str, str] = {}
        defined_funcs: Set[str] = {
            n.name for n in ast.walk(tree)
            if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))
        }
        preserved = _PY_PRESERVED_NAMES | defined_funcs

        def norm_var(name: str) -> str:
            if name in preserved:
                return name
            mapped = var_map.get(name)
            if mapped is None:
                mapped = f"v{len(var_map)}"
                var_map[name] = mapped
            return mapped

        struct_tokens: List[str] = []
        node_types: List[str] = []

        def visit(node: ast.AST) -> None:
            tname = type(node).__name__
            node_types.append(tname)

            if isinstance(node, ast.Name):
                struct_tokens.append(f"Name:{norm_var(node.id)}")
                return
            if isinstance(node, ast.arg):
                struct_tokens.append(f"arg:{norm_var(node.arg)}")
                if node.annotation is not None:
                    visit(node.annotation)
                return
            if isinstance(node, ast.Constant):
                struct_tokens.append(f"Const:{type(node.value).__name__}:{node.value!r}")
                return
            if isinstance(node, ast.Attribute):
                struct_tokens.append(f"Attr:.{node.attr}")
                visit(node.value)
                return
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                struct_tokens.append(f"{tname}:{node.name}")
                for d in getattr(node, "decorator_list", ()):
                    visit(d)
                if hasattr(node, "args") and node.args is not None:
                    visit(node.args)
                body = node.body
                start = 1 if (body and cls._is_docstring(body[0])) else 0
                for child in body[start:]:
                    visit(child)
                return
            if isinstance(node, ast.Module):
                struct_tokens.append("Module")
                body = node.body
                start = 1 if (body and cls._is_docstring(body[0])) else 0
                for child in body[start:]:
                    visit(child)
                return

            struct_tokens.append(tname)
            for child in ast.iter_child_nodes(node):
                visit(child)

        visit(tree)

        struct_hash = hashlib.sha256("|".join(struct_tokens).encode("utf-8")).hexdigest()
        ngrams: Counter = Counter()
        L = len(node_types)
        if L == 1:
            ngrams[("1", node_types[0])] += 1
        else:
            for i in range(L - 1):
                ngrams[("2", node_types[i], node_types[i + 1])] += 1
            for i in range(L - 2):
                ngrams[("3", node_types[i], node_types[i + 1], node_types[i + 2])] += 1
        return struct_hash, ngrams

    @staticmethod
    def _extract_clike_signature(code: str) -> Tuple[str, Counter]:
        var_map: Dict[str, str] = {}
        struct_tokens: List[str] = []
        skel_types: List[str] = []

        for m in _CLIKE_TOKEN_RE.finditer(code):
            tok = m.group(0)
            if tok.startswith("//") or tok.startswith("/*"):
                continue
            if tok[0] in ('"', "'", "`"):
                struct_tokens.append("STR")
                skel_types.append("STR")
            elif tok[0].isdigit():
                struct_tokens.append(f"NUM:{tok}")
                skel_types.append("NUM")
            elif tok[0].isalpha() or tok[0] == "_":
                if tok in _CLIKE_KEYWORDS:
                    struct_tokens.append(f"KW:{tok}")
                    skel_types.append(f"KW_{tok}")
                else:
                    mapped = var_map.get(tok)
                    if mapped is None:
                        mapped = f"id{len(var_map)}"
                        var_map[tok] = mapped
                    struct_tokens.append(f"ID:{mapped}")
                    skel_types.append("ID")
            elif tok in "{}()[]":
                struct_tokens.append(f"BR:{tok}")
                skel_types.append(f"BR_{tok}")
            else:
                struct_tokens.append(f"OP:{tok}")
                skel_types.append(f"OP_{tok}")

        struct_hash = hashlib.sha256("|".join(struct_tokens).encode("utf-8")).hexdigest()
        ngrams: Counter = Counter()
        L = len(skel_types)
        if L == 1:
            ngrams[("1", skel_types[0])] += 1
        else:
            for i in range(L - 1):
                ngrams[("2", skel_types[i], skel_types[i + 1])] += 1
            for i in range(L - 2):
                ngrams[("3", skel_types[i], skel_types[i + 1], skel_types[i + 2])] += 1
        return struct_hash, ngrams

    def extract_signature(self, code: str, lang: str = "python") -> Tuple[str, Counter]:
        norm_lang = (lang or "python").lower()
        key = (norm_lang, hashlib.sha256(code.encode("utf-8", errors="replace")).hexdigest())
        cached = self._cache.get(key)
        if cached is not None:
            return cached

        if norm_lang in ("python", "python3", "py"):
            try:
                sig = self._extract_python_signature(code)
            except SyntaxError:
                sig = self._extract_clike_signature(code)
        else:
            sig = self._extract_clike_signature(code)

        if len(self._cache) >= self._max_cache:
            self._cache.clear()
        self._cache[key] = sig
        return sig

    @staticmethod
    def jaccard_distance(c1: Counter, c2: Counter) -> float:
        if not c1 and not c2:
            return 0.0
        if not c1 or not c2:
            return 1.0
        if len(c1) > len(c2):
            c1, c2 = c2, c1
        inter = 0
        for k, v in c1.items():
            v2 = c2.get(k)
            if v2:
                inter += v if v < v2 else v2
        union = sum(c1.values()) + sum(c2.values()) - inter
        if union <= 0:
            return 0.0
        return 1.0 - (inter / union)

    def is_novel(
        self,
        candidate_code: str,
        archive_codes: Sequence[str],
        lang: str = "python",
        min_distance: float = 0.08,
    ) -> Tuple[bool, float]:
        if not archive_codes:
            return True, 1.0

        cand_hash, cand_ngrams = self.extract_signature(candidate_code, lang=lang)
        min_dist = 1.0

        for arch_code in archive_codes:
            if not arch_code:
                continue
            arch_hash, arch_ngrams = self.extract_signature(arch_code, lang=lang)
            if cand_hash == arch_hash:
                return False, 0.0
            dist = self.jaccard_distance(cand_ngrams, arch_ngrams)
            if dist < min_dist:
                min_dist = dist
                if min_dist == 0.0:
                    return False, 0.0

        return min_dist >= float(min_distance), round(min_dist, 6)


# =====================================================================
# 3. Pareto Space-Time Selector (EffiBench-X Memory Integral)
# =====================================================================

@dataclass
class ParetoRecord:
    candidate_id: str
    wall_ms: float
    peak_rss_kb: float
    cpu_cycles: int = 0
    space_time_integral: float = 0.0
    valid: bool = True
    speedup: float = 1.0
    code: Optional[str] = None
    metadata: Dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        self.wall_ms = float(self.wall_ms)
        self.peak_rss_kb = float(self.peak_rss_kb)
        self.cpu_cycles = int(self.cpu_cycles)
        self.space_time_integral = round(
            max(self.wall_ms, 0.001) * max(self.peak_rss_kb, 1.0), 4
        )


class ParetoSpaceTimeSelector:
    """
    Multi-objective selector balancing runtime (`wall_ms`, `cpu_cycles`) and
    memory footprint (`peak_rss_kb`) using EffiBench-X's Space-Time Memory
    Integral: `max(wall_ms, 0.001) * max(peak_rss_kb, 1.0)`.
    """

    @staticmethod
    def compute_space_time_integral(wall_ms: float, peak_rss_kb: float) -> float:
        return round(max(float(wall_ms), 0.001) * max(float(peak_rss_kb), 1.0), 4)

    @classmethod
    def _coerce_record(cls, rec: Union[ParetoRecord, Dict[str, Any]], idx: int) -> ParetoRecord:
        if isinstance(rec, ParetoRecord):
            return rec
        cid = str(
            rec.get("candidate_id")
            or rec.get("id")
            or rec.get("name")
            or f"cand_{idx}"
        )
        wall_ms = float(rec.get("wall_ms", rec.get("cand_wall_ms", 0.0)))
        peak_rss_kb = float(rec.get("peak_rss_kb", rec.get("cand_peak_rss_kb", 1.0)))
        cpu_cycles = int(rec.get("cpu_cycles", rec.get("cand_cpu_cycles", 0)))
        valid = bool(rec.get("valid", True))
        speedup = float(rec.get("speedup", rec.get("cycle_speedup", 1.0)))
        code = rec.get("code")
        known = {
            "candidate_id", "id", "name", "wall_ms", "cand_wall_ms",
            "peak_rss_kb", "cand_peak_rss_kb", "cpu_cycles", "cand_cpu_cycles",
            "space_time_integral", "valid", "speedup", "cycle_speedup", "code", "metadata",
        }
        meta = dict(rec.get("metadata") or {})
        for k, v in rec.items():
            if k not in known:
                meta[k] = v
        return ParetoRecord(
            candidate_id=cid,
            wall_ms=wall_ms,
            peak_rss_kb=peak_rss_kb,
            cpu_cycles=cpu_cycles,
            valid=valid,
            speedup=speedup,
            code=code,
            metadata=meta,
        )

    @staticmethod
    def dominates(a: ParetoRecord, b: ParetoRecord) -> bool:
        return (
            a.wall_ms <= b.wall_ms
            and a.peak_rss_kb <= b.peak_rss_kb
            and (a.wall_ms < b.wall_ms or a.peak_rss_kb < b.peak_rss_kb)
        )

    @classmethod
    def compute_pareto_frontier(
        cls, records: Sequence[Union[ParetoRecord, Dict[str, Any]]]
    ) -> List[ParetoRecord]:
        coerced = [
            cls._coerce_record(r, i)
            for i, r in enumerate(records)
        ]
        valid_records = [r for r in coerced if r.valid]
        if not valid_records:
            return []

        frontier: List[ParetoRecord] = []
        for cand in valid_records:
            dominated = False
            for other in valid_records:
                if other is cand:
                    continue
                if cls.dominates(other, cand):
                    dominated = True
                    break
            if not dominated:
                frontier.append(cand)

        frontier.sort(
            key=lambda r: (r.space_time_integral, r.wall_ms, r.peak_rss_kb, r.cpu_cycles)
        )
        return frontier

    @classmethod
    def select_best(
        cls, records: Sequence[Union[ParetoRecord, Dict[str, Any]]]
    ) -> Optional[ParetoRecord]:
        frontier = cls.compute_pareto_frontier(records)
        return frontier[0] if frontier else None


# =====================================================================
# 4. 3-Stage Evaluator Cascade
# =====================================================================

@dataclass
class CascadeResult:
    candidate_id: str
    passed: bool
    stage_reached: int
    pruned_at_stage: Optional[int]
    reason: str
    novelty_distance: float = 0.0
    invariant_score: float = 0.0
    speedup: float = 0.0
    wall_ms: float = 0.0
    peak_rss_kb: float = 0.0
    cpu_cycles: int = 0
    space_time_integral: float = 0.0
    stage_timings_ms: Dict[int, float] = field(default_factory=dict)
    pareto_record: Optional[ParetoRecord] = None


class EvaluatorCascade:
    """
    3-Stage Verification Cascade:
      - Stage 0: Syntax + `ASTNoveltyJudge` + `InvariantContract` + `SecurityWatchdog`
      - Stage 1: Fast property/smoke check on small input (isolated subprocess)
      - Stage 2: Full `DeterministicVerifier` A-B-B-A + `HWTelemetry.compare_python_hw`
                 + `ParetoSpaceTimeSelector`
    """

    def __init__(
        self,
        manifest_path: Optional[str] = None,
        novelty_min_distance: float = 0.08,
        stage1_timeout_s: float = 5.0,
        hw_reps: int = 1,
        lang: str = "python",
        bench_reps: Optional[int] = None,
    ):
        m_path = manifest_path or os.path.join(_HERE, "manifest.json")
        self.manifest = ImmutableManifest(m_path)
        self.watchdog = SecurityWatchdog(self.manifest)
        self.verifier = DeterministicVerifier(self.manifest, self.watchdog)
        if bench_reps is not None:
            self.verifier.reps = max(1, int(bench_reps))
            self.verifier.cheap_pairs = min(self.verifier.cheap_pairs, self.verifier.reps)

        self.novelty_judge = ASTNoveltyJudge()
        self.pareto_selector = ParetoSpaceTimeSelector()
        self.novelty_min_distance = float(novelty_min_distance)
        self.stage1_timeout_s = float(stage1_timeout_s)
        self.hw_reps = max(1, int(hw_reps))
        self.lang = (lang or "python").lower()

        self.pruned_at_stage: Dict[int, int] = {0: 0, 1: 0, 2: 0}
        self.total_evaluated: int = 0
        self.total_passed: int = 0
        self.stage_timings_total_ms: Dict[int, float] = {0: 0.0, 1: 0.0, 2: 0.0}

    def get_stats(self) -> Dict[str, Any]:
        return {
            "total_evaluated": self.total_evaluated,
            "total_passed": self.total_passed,
            "pruned_at_stage": dict(self.pruned_at_stage),
            "stage_timings_total_ms": {
                k: round(v, 3) for k, v in self.stage_timings_total_ms.items()
            },
        }

    @staticmethod
    def _detect_entry_signature(code: str) -> Tuple[Optional[str], int]:
        try:
            tree = ast.parse(code)
        except SyntaxError:
            return None, 0
        funcs = [n for n in tree.body if isinstance(n, ast.FunctionDef)]
        if not funcs:
            return None, 0
        for preferred in ("run_benchmark", "solve", "main"):
            for fn in funcs:
                if fn.name == preferred:
                    return fn.name, len(fn.args.args)
        return funcs[-1].name, len(funcs[-1].args.args)

    def _run_stage0(
        self,
        baseline_code: str,
        candidate_code: str,
        archive_codes: Sequence[str],
        contract: InvariantContract,
        lang: str,
    ) -> Tuple[bool, float, float, str]:
        # 1. Syntax check
        valid_syn, syn_err = DiffSearchReplaceEngine.validate_syntax(candidate_code, lang=lang)
        if not valid_syn:
            return False, 0.0, 0.0, f"Stage 0 syntax error: {syn_err}"

        # 2. SecurityWatchdog check (Python)
        if lang in ("python", "python3", "py"):
            safe, sec_reason = self.watchdog.inspect_code(candidate_code)
            if not safe:
                return False, 0.0, 0.0, f"Stage 0 security rejection: {sec_reason}"

        # 3. AST Novelty check (<1ms)
        novel, dist = self.novelty_judge.is_novel(
            candidate_code,
            archive_codes,
            lang=lang,
            min_distance=self.novelty_min_distance,
        )
        if not novel:
            return False, dist, 0.0, (
                f"Stage 0 structural clone rejected (jaccard_distance={dist:.4f} < {self.novelty_min_distance})"
            )

        # 4. InvariantContract check
        inv_ok, inv_score, inv_reasons = contract.check(candidate_code)
        if not inv_ok:
            return False, dist, inv_score, f"Stage 0 invariant violation: {'; '.join(inv_reasons)}"

        return True, dist, inv_score, "Stage 0 passed"

    def _run_stage1(
        self,
        baseline_code: str,
        candidate_code: str,
        smoke_fn: Optional[Callable[[str, str], Tuple[bool, str]]] = None,
        smoke_inputs: Optional[Sequence[Tuple[Any, ...]]] = None,
    ) -> Tuple[bool, str]:
        if smoke_fn is not None:
            try:
                ok, msg = smoke_fn(baseline_code, candidate_code)
                return bool(ok), f"Stage 1 smoke_fn: {msg}"
            except Exception as exc:
                return False, f"Stage 1 smoke_fn exception: {exc}"

        entry_name, n_args = self._detect_entry_signature(baseline_code)
        if not entry_name:
            return False, "Stage 1: no entry function detected in baseline"

        if n_args > 0 and smoke_inputs is None:
            f_res = PropertyFuzzer.fuzz_python_function(
                baseline_code,
                candidate_code,
                func_name=entry_name,
                timeout_s=self.stage1_timeout_s,
            )
            if f_res.status == "COUNTEREXAMPLE":
                return False, f"Stage 1 PropertyFuzzer counterexample: {f_res.detail}"
            return True, f"Stage 1 PropertyFuzzer: {f_res.status} ({f_res.detail})"

        # Fast single-subprocess isolated smoke equivalence check
        cases = list(smoke_inputs) if smoke_inputs is not None else [()]
        scratch_dir = os.path.join(_HERE, ".scratch")
        os.makedirs(scratch_dir, exist_ok=True)
        driver = (
            "import json\n"
            f"BASE = {baseline_code!r}\n"
            f"CAND = {candidate_code!r}\n"
            f"FN = {entry_name!r}\n"
            f"CASES = {cases!r}\n"
            "ns_b, ns_c = {}, {}\n"
            "try:\n"
            "    exec(BASE, ns_b)\n"
            "    exec(CAND, ns_c)\n"
            "    fb = ns_b.get(FN)\n"
            "    fc = ns_c.get(FN)\n"
            "    if not callable(fb) or not callable(fc):\n"
            "        print('__S1__:' + json.dumps({'ok': False, 'reason': 'entry function missing'}))\n"
            "        raise SystemExit(0)\n"
            "    for args in CASES:\n"
            "        rb = fb(*args)\n"
            "        rc = fc(*args)\n"
            "        if rb != rc:\n"
            "            print('__S1__:' + json.dumps({'ok': False, 'reason': f'output mismatch on args={args!r}: expected {rb!r}, got {rc!r}'}))\n"
            "            raise SystemExit(0)\n"
            "    print('__S1__:' + json.dumps({'ok': True, 'reason': f'matched {len(CASES)} smoke case(s)'}))\n"
            "except Exception as e:\n"
            "    print('__S1__:' + json.dumps({'ok': False, 'reason': f'runtime exception: {type(e).__name__}: {e}'}))\n"
        )
        tmp_path = None
        try:
            with tempfile.NamedTemporaryFile(
                "w", suffix=".py", dir=scratch_dir, delete=False, encoding="utf-8"
            ) as tmp:
                tmp.write(driver)
                tmp_path = tmp.name
            proc = subprocess.run(
                [sys.executable, tmp_path],
                capture_output=True,
                text=True,
                timeout=self.stage1_timeout_s,
            )
            if proc.returncode != 0:
                tail = (proc.stderr or "").strip().splitlines()
                return False, f"Stage 1 subprocess error: {tail[-1] if tail else proc.returncode}"
            for ln in reversed(proc.stdout.splitlines()):
                if ln.startswith("__S1__:"):
                    payload = json.loads(ln.split("__S1__:", 1)[1])
                    return bool(payload.get("ok")), f"Stage 1: {payload.get('reason', '')}"
            return False, "Stage 1: smoke marker missing"
        except subprocess.TimeoutExpired:
            return False, f"Stage 1 smoke timeout ({self.stage1_timeout_s}s)"
        except Exception as exc:
            return False, f"Stage 1 failure: {exc}"
        finally:
            if tmp_path and os.path.exists(tmp_path):
                try:
                    os.remove(tmp_path)
                except OSError:
                    pass

    @staticmethod
    def _wrap_for_benchmark(code: str, bench_call: Optional[str]) -> str:
        entry_name, n_args = EvaluatorCascade._detect_entry_signature(code)
        if entry_name == "run_benchmark" and n_args == 0:
            return code
        if bench_call:
            return f"{code}\n\ndef run_benchmark():\n    return {bench_call}\n"
        return code

    def _run_stage2(
        self,
        candidate_id: str,
        baseline_code: str,
        candidate_code: str,
        bench_call: Optional[str] = None,
    ) -> Tuple[bool, Dict[str, Any], Optional[ParetoRecord], str]:
        base_bench = self._wrap_for_benchmark(baseline_code, bench_call)
        cand_bench = self._wrap_for_benchmark(candidate_code, bench_call)

        det = self.verifier.evaluate(base_bench, cand_bench)
        if not det.get("valid"):
            return False, det, None, f"Stage 2 DeterministicVerifier rejected: {det.get('log', '')}"

        hw = HWTelemetry.compare_python_hw(
            base_bench,
            cand_bench,
            func_name="run_benchmark",
            reps=self.hw_reps,
        )
        if hw.get("ok"):
            wall_ms = float(hw.get("cand_wall_ms") or det.get("cand_ms") or 0.001)
            peak_rss_kb = float(hw.get("cand_peak_rss_kb") or 1.0)
            cpu_cycles = int(hw.get("cand_cpu_cycles") or 0)
        else:
            wall_ms = float(det.get("cand_ms") or 0.001)
            peak_rss_kb = 1.0
            cpu_cycles = 0

        speedup = float(det.get("score") or 1.0)
        integral = ParetoSpaceTimeSelector.compute_space_time_integral(wall_ms, peak_rss_kb)
        record = ParetoRecord(
            candidate_id=candidate_id,
            wall_ms=wall_ms,
            peak_rss_kb=peak_rss_kb,
            cpu_cycles=cpu_cycles,
            space_time_integral=integral,
            valid=True,
            speedup=speedup,
            code=candidate_code,
            metadata={
                "det_log": det.get("log", ""),
                "hw_backend": hw.get("backend", "none"),
                "cycle_speedup": hw.get("cycle_speedup", speedup),
                "rss_reduction_pct": hw.get("rss_reduction_pct", 0.0),
                "page_fault_delta": hw.get("page_fault_delta", 0),
            },
        )
        return True, {"det": det, "hw": hw}, record, (
            f"Stage 2 passed (speedup={speedup:.2f}x, wall_ms={wall_ms:.3f}, "
            f"peak_rss_kb={peak_rss_kb:.1f}, space_time_integral={integral:.2f})"
        )

    def evaluate_candidate(
        self,
        baseline_code: str,
        candidate_code: str,
        candidate_id: str = "candidate",
        archive_codes: Optional[Sequence[str]] = None,
        contract: Optional[InvariantContract] = None,
        smoke_fn: Optional[Callable[[str, str], Tuple[bool, str]]] = None,
        smoke_inputs: Optional[Sequence[Tuple[Any, ...]]] = None,
        bench_call: Optional[str] = None,
        lang: Optional[str] = None,
    ) -> CascadeResult:
        use_lang = (lang or self.lang or "python").lower()
        archive = list(archive_codes) if archive_codes is not None else [baseline_code]
        inv_contract = contract or SemanticFlowAnalyzer.build_contract(baseline_code, lang=use_lang)

        self.total_evaluated += 1
        stage_timings: Dict[int, float] = {}

        # --- Stage 0 ---
        t0 = time.perf_counter()
        ok0, dist, inv_score, msg0 = self._run_stage0(
            baseline_code, candidate_code, archive, inv_contract, use_lang
        )
        dt0 = (time.perf_counter() - t0) * 1000.0
        stage_timings[0] = round(dt0, 4)
        self.stage_timings_total_ms[0] += dt0
        if not ok0:
            self.pruned_at_stage[0] += 1
            return CascadeResult(
                candidate_id=candidate_id,
                passed=False,
                stage_reached=0,
                pruned_at_stage=0,
                reason=msg0,
                novelty_distance=dist,
                invariant_score=inv_score,
                stage_timings_ms=stage_timings,
            )

        # --- Stage 1 ---
        t1 = time.perf_counter()
        ok1, msg1 = self._run_stage1(
            baseline_code,
            candidate_code,
            smoke_fn=smoke_fn,
            smoke_inputs=smoke_inputs,
        )
        dt1 = (time.perf_counter() - t1) * 1000.0
        stage_timings[1] = round(dt1, 4)
        self.stage_timings_total_ms[1] += dt1
        if not ok1:
            self.pruned_at_stage[1] += 1
            return CascadeResult(
                candidate_id=candidate_id,
                passed=False,
                stage_reached=1,
                pruned_at_stage=1,
                reason=msg1,
                novelty_distance=dist,
                invariant_score=inv_score,
                stage_timings_ms=stage_timings,
            )

        # --- Stage 2 ---
        t2 = time.perf_counter()
        ok2, _, rec, msg2 = self._run_stage2(
            candidate_id,
            baseline_code,
            candidate_code,
            bench_call=bench_call,
        )
        dt2 = (time.perf_counter() - t2) * 1000.0
        stage_timings[2] = round(dt2, 4)
        self.stage_timings_total_ms[2] += dt2
        if not ok2 or rec is None:
            self.pruned_at_stage[2] += 1
            return CascadeResult(
                candidate_id=candidate_id,
                passed=False,
                stage_reached=2,
                pruned_at_stage=2,
                reason=msg2,
                novelty_distance=dist,
                invariant_score=inv_score,
                stage_timings_ms=stage_timings,
            )

        self.total_passed += 1
        return CascadeResult(
            candidate_id=candidate_id,
            passed=True,
            stage_reached=2,
            pruned_at_stage=None,
            reason=msg2,
            novelty_distance=dist,
            invariant_score=inv_score,
            speedup=rec.speedup,
            wall_ms=rec.wall_ms,
            peak_rss_kb=rec.peak_rss_kb,
            cpu_cycles=rec.cpu_cycles,
            space_time_integral=rec.space_time_integral,
            stage_timings_ms=stage_timings,
            pareto_record=rec,
        )

    def evaluate_batch(
        self,
        baseline_code: str,
        candidates: Sequence[Union[Tuple[str, str], str]],
        archive_codes: Optional[List[str]] = None,
        smoke_fn: Optional[Callable[[str, str], Tuple[bool, str]]] = None,
        smoke_inputs: Optional[Sequence[Tuple[Any, ...]]] = None,
        bench_call: Optional[str] = None,
        lang: Optional[str] = None,
    ) -> Dict[str, Any]:
        use_lang = (lang or self.lang or "python").lower()
        working_archive: List[str] = (
            list(archive_codes) if archive_codes is not None else [baseline_code]
        )
        contract = SemanticFlowAnalyzer.build_contract(baseline_code, lang=use_lang)

        results: List[CascadeResult] = []
        survivor_records: List[ParetoRecord] = []

        for idx, item in enumerate(candidates):
            if isinstance(item, tuple):
                cid, cand_code = item[0], item[1]
            else:
                cid, cand_code = f"cand_{idx}", item

            res = self.evaluate_candidate(
                baseline_code=baseline_code,
                candidate_code=cand_code,
                candidate_id=cid,
                archive_codes=working_archive,
                contract=contract,
                smoke_fn=smoke_fn,
                smoke_inputs=smoke_inputs,
                bench_call=bench_call,
                lang=use_lang,
            )
            results.append(res)
            if res.stage_reached >= 1:
                working_archive.append(cand_code)
            if res.passed and res.pareto_record is not None:
                survivor_records.append(res.pareto_record)

        frontier = self.pareto_selector.compute_pareto_frontier(survivor_records)
        best = self.pareto_selector.select_best(survivor_records)

        return {
            "results": results,
            "passed_count": len(survivor_records),
            "pruned_at_stage": dict(self.pruned_at_stage),
            "pareto_frontier": frontier,
            "best_candidate": best,
            "stats": self.get_stats(),
        }


# =====================================================================
# 5. Standalone Verification Suite
# =====================================================================

def _run_self_test() -> None:
    print("=== SOTA v5 Frontier 1: evolver_cascade.py Self-Test ===")

    # -----------------------------------------------------------------
    # Test 1: DiffSearchReplaceEngine multi-file atomic apply + rollback
    # -----------------------------------------------------------------
    engine = DiffSearchReplaceEngine()
    files_initial = {
        "math_ops.py": (
            "def sum_squares(n):\n"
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

    # Apply with trailing whitespace + indentation tolerance across 2 files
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
    parsed_blocks = engine.parse_diff_blocks(good_diff)
    assert len(parsed_blocks) == 2, f"Expected 2 parsed blocks, got {len(parsed_blocks)}"

    apply_ok = engine.apply_diff(files_initial, good_diff, lang="python")
    assert apply_ok.ok and not apply_ok.rolled_back, f"Multi-file apply failed: {apply_ok.errors}"
    assert apply_ok.applied_hunks == 2
    assert "(n - 1) * n * (2 * n - 1) // 6" in apply_ok.files["math_ops.py"]
    assert "return 100 * 99 // 2" in apply_ok.files["runner.py"]

    # Rollback test: 1st hunk valid on math_ops.py, 2nd hunk introduces invalid syntax on runner.py
    bad_syntax_diff = (
        "### FILE: math_ops.py\n"
        "<<<<<<< SEARCH\n"
        "    return total\n"
        "=======\n"
        "    return total + 0\n"
        ">>>>>>> REPLACE\n"
        "### FILE: runner.py\n"
        "<<<<<<< SEARCH\n"
        "    return acc\n"
        "=======\n"
        "    return (((acc\n"
        ">>>>>>> REPLACE\n"
    )
    apply_bad = engine.apply_diff(files_initial, bad_syntax_diff, lang="python")
    assert not apply_bad.ok and apply_bad.rolled_back, "Expected atomic rollback on syntax error"
    assert apply_bad.files == files_initial, "Rolled-back files did not match original snapshot"

    # C++ multi-hunk apply + brace-unbalance rollback
    cpp_src = (
        "int fast_calc(int n) {\n"
        "    int s = 0;\n"
        "    for (int i = 0; i < n; ++i) s += i;\n"
        "    return s;\n"
        "}\n"
    )
    cpp_bad_diff = (
        "<<<<<<< SEARCH\n"
        "    int s = 0;\n"
        "=======\n"
        "    int s = 0; {\n"
        ">>>>>>> REPLACE\n"
    )
    cpp_res = engine.apply_diff(cpp_src, cpp_bad_diff, lang="cpp")
    assert not cpp_res.ok and cpp_res.rolled_back and cpp_res.code == cpp_src
    print(
        f"[PASS] Test 1 DiffSearchReplaceEngine: multi-file apply ok "
        f"(modes={apply_ok.matched_modes}), atomic rollback verified on Python + C++"
    )

    # -----------------------------------------------------------------
    # Test 2: ASTNoveltyJudge clone rejection in <1ms + C++ skeleton
    # -----------------------------------------------------------------
    judge = ASTNoveltyJudge()
    base_py = (
        "def run_benchmark():\n"
        "    total = 0\n"
        "    for i in range(50000):\n"
        "        total += i\n"
        "    return total\n"
    )
    clone_py = (
        "def run_benchmark():\n"
        '    """Renamed docstring clone."""\n'
        "    # comment ignored\n"
        "    accumulator = 0\n"
        "    for idx in range(50000):\n"
        "        accumulator += idx\n"
        "    return accumulator\n"
    )
    novel_py = (
        "def run_benchmark():\n"
        "    n = 50000\n"
        "    return n * (n - 1) // 2\n"
    )
    # Warm archive signature once, then measure cold candidate clone rejection latency
    judge.extract_signature(base_py, lang="python")
    t_clone_0 = time.perf_counter()
    is_nov_clone, dist_clone = judge.is_novel(clone_py, [base_py], lang="python", min_distance=0.08)
    clone_ms = (time.perf_counter() - t_clone_0) * 1000.0
    assert not is_nov_clone and dist_clone == 0.0, f"Clone not rejected: {is_nov_clone}, {dist_clone}"
    assert clone_ms < 1.0, f"Clone rejection exceeded 1ms budget: {clone_ms:.3f}ms"

    is_nov_new, dist_new = judge.is_novel(novel_py, [base_py], lang="python", min_distance=0.08)
    assert is_nov_new and dist_new > 0.08, f"Novel candidate rejected: {is_nov_new}, {dist_new}"

    cpp_clone = (
        "int fast_calc(int limit) {\n"
        "    // renamed vars\n"
        "    int acc = 0;\n"
        "    for (int k = 0; k < limit; ++k) acc += k;\n"
        "    return acc;\n"
        "}\n"
    )
    is_nov_cpp, dist_cpp = judge.is_novel(cpp_clone, [cpp_src], lang="cpp", min_distance=0.08)
    assert not is_nov_cpp and dist_cpp == 0.0
    print(
        f"[PASS] Test 2 ASTNoveltyJudge: Python clone rejected in {clone_ms:.4f}ms "
        f"(dist={dist_clone:.4f}), novel dist={dist_new:.4f}, C++ clone dist={dist_cpp:.4f}"
    )

    # -----------------------------------------------------------------
    # Test 3: ParetoSpaceTimeSelector (EffiBench-X Memory Integral)
    # -----------------------------------------------------------------
    selector = ParetoSpaceTimeSelector()
    records = [
        {"candidate_id": "fast_heavy_ram", "wall_ms": 2.5, "peak_rss_kb": 42000.0, "cpu_cycles": 4_000_000},
        {"candidate_id": "balanced_winner", "wall_ms": 3.0, "peak_rss_kb": 14000.0, "cpu_cycles": 4_500_000},
        {"candidate_id": "dominated_slow_heavy", "wall_ms": 6.0, "peak_rss_kb": 45000.0, "cpu_cycles": 9_000_000},
        {"candidate_id": "dominated_mid", "wall_ms": 4.0, "peak_rss_kb": 20000.0, "cpu_cycles": 6_000_000},
        {"candidate_id": "ultra_low_ram", "wall_ms": 8.0, "peak_rss_kb": 9000.0, "cpu_cycles": 11_000_000},
    ]
    frontier = selector.compute_pareto_frontier(records)
    frontier_ids = {r.candidate_id for r in frontier}
    assert frontier_ids == {"fast_heavy_ram", "balanced_winner", "ultra_low_ram"}, (
        f"Unexpected Pareto frontier: {frontier_ids}"
    )
    best_pareto = selector.select_best(records)
    assert best_pareto is not None and best_pareto.candidate_id == "balanced_winner", (
        f"Expected balanced_winner, got {best_pareto}"
    )
    print(
        f"[PASS] Test 3 ParetoSpaceTimeSelector: frontier={sorted(frontier_ids)}, "
        f"best={best_pareto.candidate_id} (integral={best_pareto.space_time_integral:.1f})"
    )

    # -----------------------------------------------------------------
    # Test 4: EvaluatorCascade 3-stage pruning + real Stage 2 winner
    # -----------------------------------------------------------------
    baseline_bench = (
        "def run_benchmark():\n"
        "    total = 0\n"
        "    for i in range(40000):\n"
        "        total += i\n"
        "    return total\n"
    )
    buggy_mutant_stage1 = (
        "def run_benchmark():\n"
        "    n = 40000\n"
        "    return n * (n + 1) // 2\n"  # Off-by-one bug! Passes Stage 0, pruned at Stage 1
    )
    valid_closed_form = (
        "def run_benchmark():\n"
        "    n = 40000\n"
        "    return n * (n - 1) // 2\n"  # Exact equivalence, passes Stage 0, 1, and 2!
    )

    cascade = EvaluatorCascade(bench_reps=3, hw_reps=1, stage1_timeout_s=5.0)
    batch = cascade.evaluate_batch(
        baseline_code=baseline_bench,
        candidates=[
            ("clone_stage0", clone_py),
            ("buggy_stage1", buggy_mutant_stage1),
            ("closed_form_winner", valid_closed_form),
        ],
    )
    r_clone, r_buggy, r_winner = batch["results"]
    assert not r_clone.passed and r_clone.pruned_at_stage == 0, f"Clone not pruned at Stage 0: {r_clone}"
    assert not r_buggy.passed and r_buggy.pruned_at_stage == 1, f"Buggy mutant not pruned at Stage 1: {r_buggy}"
    assert r_winner.passed and r_winner.stage_reached == 2 and r_winner.pruned_at_stage is None, (
        f"Valid winner failed Stage 2: {r_winner}"
    )
    assert batch["pruned_at_stage"] == {0: 1, 1: 1, 2: 0}, f"Unexpected stats: {batch['pruned_at_stage']}"
    assert batch["best_candidate"] is not None
    assert batch["best_candidate"].candidate_id == "closed_form_winner"
    print(
        f"[PASS] Test 4 EvaluatorCascade: pruned_at_stage={batch['pruned_at_stage']}, "
        f"winner={r_winner.candidate_id} speedup={r_winner.speedup:.2f}x "
        f"wall_ms={r_winner.wall_ms:.4f} peak_rss_kb={r_winner.peak_rss_kb:.1f} "
        f"integral={r_winner.space_time_integral:.2f}"
    )


if __name__ == "__main__":
    _run_self_test()
