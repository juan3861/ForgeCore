"""
ForgeCore SOTA v10 — Polyglot Concrete Syntax Tree (CST) & Structural Refactoring Engine
=========================================================================================
Unifies four industrial-grade GitHub/Rust/Meta engines:
  1. `tree-sitter` + `tree-sitter-language-pack`: True polyglot parsing (Python, C, C++,
     JavaScript, TypeScript, Go, Java, Rust) extracting functions, calls, imports & loop depths.
  2. `Instagram/LibCST`: Lossless comment- and whitespace-preserving Python codemods.
  3. `ast-grep/ast-grep-py`: Structural AST pattern matching & rewriting across languages.
  4. `BLAKE3` (Rust SIMD cryptographic content hashing when available, fallback SHA-256).
"""
from __future__ import annotations

import time
from typing import Any, Dict, List, Optional, Set, Tuple

import ast_grep_py
import libcst as cst
from tree_sitter_language_pack import get_parser

try:
    import blake3 as _blake3
    HAS_BLAKE3 = True
except Exception:
    _blake3 = None
    HAS_BLAKE3 = False


_LANG_ALIASES: Dict[str, str] = {
    "py": "python",
    "python": "python",
    "js": "javascript",
    "javascript": "javascript",
    "ts": "typescript",
    "typescript": "typescript",
    "c": "c",
    "cpp": "cpp",
    "c++": "cpp",
    "cc": "cpp",
    "go": "go",
    "golang": "go",
    "java": "java",
    "rs": "rust",
    "rust": "rust",
}

_FUNC_NODE_TYPES = {
    "function_definition",
    "async_function_definition",
    "function_declaration",
    "method_declaration",
    "function_item",
    "arrow_function",
}

_LOOP_NODE_TYPES = {
    "for_statement",
    "for_in_statement",
    "for_range_statement",
    "enhanced_for_statement",
    "while_statement",
    "do_statement",
    "loop_expression",
}

_CALL_NODE_TYPES = {
    "call",
    "call_expression",
    "method_invocation",
}

_IMPORT_NODE_TYPES = {
    "import_statement",
    "import_from_statement",
    "preproc_include",
    "import_declaration",
    "use_declaration",
}


def fast_content_hash(text: str) -> str:
    raw = text.encode("utf-8", errors="replace")
    if HAS_BLAKE3 and _blake3 is not None:
        return _blake3.blake3(raw).hexdigest()
    import hashlib
    return hashlib.sha256(raw).hexdigest()


class PolyglotCSTEngine:
    """Tree-sitter + LibCST + ast-grep structural analysis and safe refactoring engine."""

    @staticmethod
    def analyze_cst(code: str, lang: str = "python") -> Dict[str, Any]:
        t0 = time.perf_counter_ns()
        ts_lang = _LANG_ALIASES.get((lang or "python").strip().lower(), "python")
        parser = get_parser(ts_lang)  # type: ignore[arg-type]
        raw = code.encode("utf-8", errors="replace")
        tree = parser.parse(raw)
        root = tree.root_node

        defs: List[str] = []
        calls: Set[str] = set()
        imports: Set[str] = set()
        loop_count = 0
        max_loop_depth = 0
        has_syntax_error = bool(root.has_error)

        stack: List[Tuple[Any, int]] = [(root, 0)]
        while stack:
            node, ldepth = stack.pop()
            ntype = node.type
            next_ldepth = ldepth
            if ntype in _LOOP_NODE_TYPES:
                loop_count += 1
                next_ldepth = ldepth + 1
                if next_ldepth > max_loop_depth:
                    max_loop_depth = next_ldepth
            elif ntype in _FUNC_NODE_TYPES:
                name_node = node.child_by_field_name("name") or node.child_by_field_name("declarator")
                if name_node is not None:
                    nm = raw[name_node.start_byte:name_node.end_byte].decode("utf-8", errors="replace").split("(")[0].strip()
                    if nm:
                        defs.append(nm)
            elif ntype in _CALL_NODE_TYPES:
                fn_node = node.child_by_field_name("function") or node.child_by_field_name("name")
                if fn_node is not None:
                    cname = raw[fn_node.start_byte:fn_node.end_byte].decode("utf-8", errors="replace").strip()
                    if cname:
                        calls.add(cname.split(".")[-1].split("::")[-1])
            elif ntype in _IMPORT_NODE_TYPES:
                imp_txt = raw[node.start_byte:node.end_byte].decode("utf-8", errors="replace").strip()
                if imp_txt:
                    imports.add(imp_txt[:120])

            for ch in reversed(node.children):
                stack.append((ch, next_ldepth))

        elapsed_ms = (time.perf_counter_ns() - t0) / 1e6
        return {
            "ok": not has_syntax_error,
            "lang": ts_lang,
            "content_hash": fast_content_hash(code),
            "hash_algo": "blake3" if HAS_BLAKE3 else "sha256",
            "syntax_ok": not has_syntax_error,
            "defs": sorted(set(defs)),
            "calls": sorted(calls),
            "imports": sorted(imports),
            "loop_count": loop_count,
            "max_loop_depth": max_loop_depth,
            "node_count": _count_nodes(root),
            "elapsed_ms": round(elapsed_ms, 3),
        }

    @staticmethod
    def ast_grep_find_and_replace(
        code: str,
        pattern: str,
        replacement: Optional[str] = None,
        lang: str = "python",
    ) -> Dict[str, Any]:
        """Executes structural AST-Grep matching and optional edit across languages."""
        sg_lang = _LANG_ALIASES.get((lang or "python").strip().lower(), "python")
        sg = ast_grep_py.SgRoot(code, sg_lang)
        root = sg.root()
        matches = root.find_all(pattern=pattern)
        hit_spans = [
            {
                "text": m.text(),
                "start_line": m.range().start.line + 1,
                "end_line": m.range().end.line + 1,
            }
            for m in matches
        ]
        rewritten = code
        if replacement is not None and matches:
            import re as _re
            edits = []
            var_names = _re.findall(r"\$(?:\$\$)?([A-Z_][A-Z0-9_]*)", pattern)
            for m in matches:
                rep_text = replacement
                for vn in sorted(set(var_names), key=len, reverse=True):
                    multi = m.get_multiple_matches(vn)
                    if multi:
                        joined = ", ".join(n.text() for n in multi)
                        rep_text = rep_text.replace(f"$$${vn}", joined)
                    single = m.get_match(vn)
                    if single is not None:
                        rep_text = rep_text.replace(f"${vn}", single.text())
                edits.append(m.replace(rep_text))
            rewritten = root.commit_edits(edits)
        return {
            "ok": True,
            "lang": sg_lang,
            "match_count": len(hit_spans),
            "matches": hit_spans,
            "rewritten_code": rewritten,
            "modified": rewritten != code,
        }

    @staticmethod
    def libcst_rename_function(
        code: str,
        old_name: str,
        new_name: str,
    ) -> Dict[str, Any]:
        """Lossless comment- and whitespace-preserving Python symbol rename via Instagram/Meta LibCST."""

        class _SafeRenamer(cst.CSTTransformer):
            def __init__(self) -> None:
                self.changes = 0

            def leave_FunctionDef(self, original_node: cst.FunctionDef, updated_node: cst.FunctionDef) -> cst.FunctionDef:
                if original_node.name.value == old_name:
                    self.changes += 1
                    return updated_node.with_changes(name=cst.Name(new_name))
                return updated_node

            def leave_Name(self, original_node: cst.Name, updated_node: cst.Name) -> cst.Name:
                if original_node.value == old_name:
                    return updated_node.with_changes(value=new_name)
                return updated_node

        mod = cst.parse_module(code)
        tx = _SafeRenamer()
        updated = mod.visit(tx)
        out_code = updated.code
        return {
            "ok": True,
            "engine": "Instagram_LibCST",
            "changes": tx.changes,
            "rewritten_code": out_code,
            "preserves_formatting": True,
        }

    @staticmethod
    def backend_capability() -> Dict[str, Any]:
        return {
            "module": "PolyglotCSTEngine",
            "tree_sitter_available": True,
            "libcst_available": True,
            "ast_grep_available": True,
            "blake3_available": HAS_BLAKE3,
            "mode": "polyglot_cst_treesitter_libcst_astgrep",
        }


def _count_nodes(root: Any) -> int:
    cnt = 0
    stk = [root]
    while stk:
        n = stk.pop()
        cnt += 1
        stk.extend(n.children)
    return cnt
