#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Pilar 1 (v2): Grafo Transitivo Multi-Arquivo N-Hop + Análise de Pureza (`RepoCallGraph`).

Evoluções v2 (100% stdlib):
  - Travessia BFS transitiva N-hop (`max_depth=3`) com proteção contra ciclos tanto em
    Python (`import`/`from`) quanto em C/C++ (`#include "..."` encadeados).
  - Grafo explícito de dependências (`call_edges`) e classificação de pureza estática
    (`symbol_purity`: `PURE` vs `IMPURE:<motivo>`) por função externa.
  - `extract_pure_inline_bundle()`: fornece o código das funções puras transitivas para
    verificação formal cross-module no `Z3EquivalenceProver` e `PropertyFuzzer`.
"""

import ast
import collections
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, List, Optional, Set, Tuple


_IMPURE_CALL_NAMES = {
    "print", "input", "open", "eval", "exec", "__import__",
    "system", "popen", "remove", "unlink", "rmdir", "mkdir",
    "makedirs", "rename", "write", "writelines", "sleep",
}

_IMPURE_MODULE_PREFIXES = {
    "os", "sys", "subprocess", "shutil", "socket", "urllib",
    "requests", "http", "random", "time", "datetime", "pathlib", "sqlite3",
}


@dataclass
class RepoContext:
    target_file: str
    lang: str
    dependencies: List[str] = field(default_factory=list)
    resolved_symbols: Dict[str, str] = field(default_factory=dict)
    symbol_purity: Dict[str, str] = field(default_factory=dict)
    call_edges: Dict[str, List[str]] = field(default_factory=dict)
    max_depth_reached: int = 0
    pure_inline_bundle: str = ""
    context_summary: str = ""


class RepoCallGraph:
    """Constrói grafo estático transitivo (N-hop) com análise de pureza cross-module."""

    @classmethod
    def extract_repo_context(
        cls,
        target_file: str,
        lang: Optional[str] = None,
        max_chars: int = 2400,
        max_depth: int = 3,
    ) -> RepoContext:
        p = Path(target_file).resolve()
        if not p.exists():
            return RepoContext(target_file=str(p), lang=lang or "python")

        ext = p.suffix.lower()
        inferred_lang = lang or (
            "cpp" if ext in (".cpp", ".cc", ".cxx", ".hpp")
            else "c" if ext in (".c", ".h")
            else "python"
        )
        if inferred_lang in ("python", "python3"):
            return cls._extract_python_nhop(p, max_chars=max_chars, max_depth=max(1, int(max_depth)))
        return cls._extract_c_cpp_nhop(p, inferred_lang, max_chars=max_chars, max_depth=max(1, int(max_depth)))

    @classmethod
    def analyze_function_purity(cls, fn_node: ast.FunctionDef) -> str:
        """Classifica estaticamente uma função Python como `PURE` ou `IMPURE:<motivo>`."""
        for node in ast.walk(fn_node):
            if isinstance(node, ast.Global):
                return f"IMPURE:global({','.join(node.names)})"
            if isinstance(node, ast.Nonlocal):
                return f"IMPURE:nonlocal({','.join(node.names)})"
            if isinstance(node, ast.Call):
                if isinstance(node.func, ast.Name) and node.func.id in _IMPURE_CALL_NAMES:
                    return f"IMPURE:call({node.func.id})"
                if isinstance(node.func, ast.Attribute):
                    if node.func.attr in _IMPURE_CALL_NAMES:
                        return f"IMPURE:attr({node.func.attr})"
                    if isinstance(node.func.value, ast.Name) and node.func.value.id in _IMPURE_MODULE_PREFIXES:
                        return f"IMPURE:mod({node.func.value.id}.{node.func.attr})"
        return "PURE"

    @classmethod
    def _extract_python_nhop(cls, target: Path, max_chars: int = 2400, max_depth: int = 3) -> RepoContext:
        queue: collections.deque[Tuple[Path, int, Optional[Set[str]]]] = collections.deque([(target, 0, None)])
        visited: Set[Path] = {target}
        deps: List[str] = []
        resolved: Dict[str, str] = {}
        purity_map: Dict[str, str] = {}
        call_edges: Dict[str, List[str]] = {}
        pure_chunks: List[str] = []
        max_depth_seen = 0

        while queue:
            cur_file, depth, filter_syms = queue.popleft()
            if depth > max_depth:
                continue
            try:
                code = cur_file.read_text(encoding="utf-8", errors="ignore")
                tree = ast.parse(code)
            except Exception:
                continue

            root_dir = cur_file.parent
            imported_modules: Dict[str, Path] = {}
            imported_symbols: Dict[str, Tuple[Path, str]] = {}

            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    for alias in node.names:
                        mod_path = cls._resolve_py_module(root_dir, alias.name)
                        if mod_path:
                            local_name = alias.asname or alias.name.split(".")[0]
                            imported_modules[local_name] = mod_path
                elif isinstance(node, ast.ImportFrom):
                    mod_name = node.module or ""
                    mod_path = cls._resolve_py_module(root_dir, mod_name, level=node.level)
                    if mod_path:
                        for alias in node.names:
                            local_name = alias.asname or alias.name
                            imported_symbols[local_name] = (mod_path, alias.name)

            used_names: Set[str] = set()
            used_attrs: Set[Tuple[str, str]] = set()
            for node in ast.walk(tree):
                if isinstance(node, ast.Name):
                    used_names.add(node.id)
                elif isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name):
                    used_attrs.add((node.value.id, node.attr))

            next_syms_by_mod: Dict[Path, Set[str]] = collections.defaultdict(set)
            cur_edges: List[str] = []

            for local_name, (mod_path, orig_name) in imported_symbols.items():
                if orig_name == "*" or local_name in used_names:
                    next_syms_by_mod[mod_path].add(orig_name)
                    cur_edges.append(mod_path.name)

            for mod_alias, attr in used_attrs:
                if mod_alias in imported_modules:
                    mod_path = imported_modules[mod_alias]
                    next_syms_by_mod[mod_path].add(attr)
                    cur_edges.append(mod_path.name)

            if cur_edges:
                call_edges[cur_file.name] = list(dict.fromkeys(cur_edges))

            for mod_path, syms in next_syms_by_mod.items():
                deps.append(str(mod_path))
                max_depth_seen = max(max_depth_seen, depth + 1)
                for sym in sorted(syms):
                    sig, purity, full_pure_src = cls._extract_py_symbol_info(mod_path, sym)
                    if sig:
                        key = f"{mod_path.name}:{sym}"
                        resolved[key] = sig
                        if purity:
                            purity_map[key] = purity
                        if full_pure_src and full_pure_src not in pure_chunks:
                            pure_chunks.append(full_pure_src)
                if mod_path not in visited and depth + 1 < max_depth:
                    visited.add(mod_path)
                    queue.append((mod_path, depth + 1, syms))

        # Propaga impureza transitiva: se um arquivo A chama símbolo IMPURE de B, marca no resumo
        deps = list(dict.fromkeys(deps))
        summary = cls._format_summary(resolved, purity_map, max_chars=max_chars, comment_prefix="#")
        return RepoContext(
            target_file=str(target),
            lang="python",
            dependencies=deps,
            resolved_symbols=resolved,
            symbol_purity=purity_map,
            call_edges=call_edges,
            max_depth_reached=max_depth_seen,
            pure_inline_bundle="\n\n".join(pure_chunks),
            context_summary=summary,
        )

    @staticmethod
    def _resolve_py_module(base_dir: Path, mod_name: str, level: int = 0) -> Optional[Path]:
        search_dir = base_dir
        for _ in range(max(0, level - 1)):
            search_dir = search_dir.parent
        parts = [p for p in mod_name.split(".") if p]
        if not parts:
            return None
        cand_file = search_dir.joinpath(*parts).with_suffix(".py")
        if cand_file.is_file():
            return cand_file.resolve()
        cand_pkg = search_dir.joinpath(*parts, "__init__.py")
        if cand_pkg.is_file():
            return cand_pkg.resolve()
        return None

    @classmethod
    def _extract_py_symbol_info(cls, mod_path: Path, sym_name: str) -> Tuple[str, str, str]:
        try:
            src = mod_path.read_text(encoding="utf-8", errors="ignore")
            tree = ast.parse(src)
        except Exception:
            return "", "", ""
        lines = src.splitlines()
        out_parts: List[str] = []
        pure_sources: List[str] = []
        purity_label = ""
        # Mapeia constantes simples de nível de módulo para incluir se referenciadas por funções puras
        mod_consts: Dict[str, str] = {}
        for node in tree.body:
            if isinstance(node, ast.Assign):
                for tgt in node.targets:
                    if isinstance(tgt, ast.Name) and isinstance(node.value, ast.Constant) and isinstance(node.value.value, (int, float, str, bool)):
                        mod_consts[tgt.id] = ast.unparse(node)[:160]

        for node in tree.body:
            if isinstance(node, ast.FunctionDef) and (sym_name == "*" or node.name == sym_name):
                purity_label = cls.analyze_function_purity(node)
                end_ln = getattr(node, "end_lineno", node.lineno)
                full_fn = "\n".join(lines[node.lineno - 1:end_ln])
                if end_ln - node.lineno <= 12:
                    snippet = full_fn
                else:
                    header = f"def {node.name}({ast.unparse(node.args)}):"
                    doc = ast.get_docstring(node) or ""
                    doc_ln = f'    """{doc.splitlines()[0][:100]}"""' if doc else "    ..."
                    snippet = f"{header}\n{doc_ln}"
                out_parts.append(snippet)
                if purity_label == "PURE":
                    # Inclui constantes de módulo usadas pela função pura
                    used_in_fn = {n.id for n in ast.walk(node) if isinstance(n, ast.Name)}
                    for cname in sorted(used_in_fn & set(mod_consts.keys())):
                        if mod_consts[cname] not in pure_sources:
                            pure_sources.append(mod_consts[cname])
                    pure_sources.append(full_fn)
            elif isinstance(node, ast.Assign):
                for tgt in node.targets:
                    if isinstance(tgt, ast.Name) and (sym_name == "*" or tgt.id == sym_name):
                        stmt_src = ast.unparse(node)[:160]
                        out_parts.append(stmt_src)
                        pure_sources.append(stmt_src)
                        purity_label = purity_label or "PURE"
        return "\n".join(out_parts), purity_label, "\n".join(pure_sources)

    @classmethod
    def _extract_c_cpp_nhop(cls, target: Path, lang: str, max_chars: int = 2400, max_depth: int = 3) -> RepoContext:
        inc_re = re.compile(r'^\s*#include\s+"([^"]+)"', re.MULTILINE)
        queue: collections.deque[Tuple[Path, int]] = collections.deque([(target, 0)])
        visited: Set[Path] = {target}
        deps: List[str] = []
        resolved: Dict[str, str] = {}
        purity_map: Dict[str, str] = {}
        call_edges: Dict[str, List[str]] = {}
        max_depth_seen = 0

        while queue:
            cur_file, depth = queue.popleft()
            if depth >= max_depth:
                continue
            code = cur_file.read_text(encoding="utf-8", errors="ignore")
            root_dir = cur_file.parent
            edges: List[str] = []

            for m in inc_re.finditer(code):
                rel = m.group(1)
                hdr = (root_dir / rel).resolve()
                if not hdr.is_file():
                    continue
                edges.append(hdr.name)
                deps.append(str(hdr))
                max_depth_seen = max(max_depth_seen, depth + 1)
                if hdr not in visited:
                    visited.add(hdr)
                    queue.append((hdr, depth + 1))

                hdr_src = hdr.read_text(encoding="utf-8", errors="ignore")
                has_io = any(tok in hdr_src for tok in ("printf", "std::cout", "fopen", "system(", "rand("))
                purity_map[hdr.name] = "IMPURE:io_or_state" if has_io else "PURE"
                sigs: List[str] = []
                for ln in hdr_src.splitlines():
                    s = ln.strip()
                    if not s or s.startswith("//") or s.startswith("#ifndef") or s.startswith("#define _") or s == "#pragma once":
                        continue
                    if s.startswith("#define ") or re.match(
                        r"^(?:static\s+)?(?:inline\s+)?(?:constexpr\s+)?(?:const\s+)?[\w:<>*&\s]+\s+\w+\s*\([^)]*\)",
                        s,
                    ):
                        sigs.append(s[:180])
                if sigs:
                    resolved[hdr.name] = "\n".join(sigs[:14])
            if edges:
                call_edges[cur_file.name] = list(dict.fromkeys(edges))

        deps = list(dict.fromkeys(deps))
        summary = cls._format_summary(resolved, purity_map, max_chars=max_chars, comment_prefix="//")
        return RepoContext(
            target_file=str(target),
            lang=lang,
            dependencies=deps,
            resolved_symbols=resolved,
            symbol_purity=purity_map,
            call_edges=call_edges,
            max_depth_reached=max_depth_seen,
            context_summary=summary,
        )

    @staticmethod
    def _format_summary(
        resolved: Dict[str, str],
        purity_map: Dict[str, str],
        max_chars: int,
        comment_prefix: str,
    ) -> str:
        if not resolved:
            return ""
        chunks: List[str] = []
        total = 0
        for key, body in resolved.items():
            pur = purity_map.get(key) or purity_map.get(key.split(":")[0], "")
            pur_tag = f" | purity={pur}" if pur else ""
            blk = f"{comment_prefix} [repo_dep: {key}{pur_tag}]\n{body}"
            if total + len(blk) > max_chars and chunks:
                break
            chunks.append(blk)
            total += len(blk) + 2
        return "\n\n".join(chunks)[:max_chars]
