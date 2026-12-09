"""
ForgeCore SOTA v9 — Industrial Whole-Repository Scale Engine (100% Python stdlib)
=================================================================================
Preserves invariant T9 (zero external dependencies) while providing:
1. MerkleASTIndex: SHA-256 content-addressed incremental Python AST indexer persisted
   atomically on disk (`O(Delta)` re-parsing on warm calls across 100+ to 10,000+ files).
2. HotConeSharder: Computes weighted N-hop call/import dependency cones around an entry
   target so multi-file neuro-symbolic optimizers focus compute strictly on hot modules.
"""
from __future__ import annotations

import ast
import hashlib
import json
import os
import time
from collections import deque
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Set, Tuple


_DEFAULT_MERKLE_INDEX_PATH = Path(r"F:\tools\forge_core\.memory\repo_merkle_ast_index.json")


class _ModuleASTVisitor(ast.NodeVisitor):
    """Extracts definitions, calls, imports and maximum loop nesting depth in one O(nodes) pass."""

    def __init__(self) -> None:
        self.defs: List[str] = []
        self.calls: Set[str] = set()
        self.imports: Set[str] = set()
        self.loop_count: int = 0
        self._cur_loop_depth: int = 0
        self.max_loop_depth: int = 0

    def visit_FunctionDef(self, node: ast.FunctionDef) -> None:
        self.defs.append(node.name)
        self.generic_visit(node)

    def visit_AsyncFunctionDef(self, node: ast.AsyncFunctionDef) -> None:
        self.defs.append(node.name)
        self.generic_visit(node)

    def visit_ClassDef(self, node: ast.ClassDef) -> None:
        self.defs.append(node.name)
        self.generic_visit(node)

    def visit_Import(self, node: ast.Import) -> None:
        for alias in node.names:
            self.imports.add(alias.name.split(".")[0])

    def visit_ImportFrom(self, node: ast.ImportFrom) -> None:
        if node.module:
            self.imports.add(node.module.split(".")[0])
            for part in node.module.split("."):
                self.imports.add(part)

    def visit_Call(self, node: ast.Call) -> None:
        if isinstance(node.func, ast.Name):
            self.calls.add(node.func.id)
        elif isinstance(node.func, ast.Attribute):
            self.calls.add(node.func.attr)
        self.generic_visit(node)

    def _visit_loop(self, node: ast.AST) -> None:
        self.loop_count += 1
        self._cur_loop_depth += 1
        if self._cur_loop_depth > self.max_loop_depth:
            self.max_loop_depth = self._cur_loop_depth
        self.generic_visit(node)
        self._cur_loop_depth -= 1

    def visit_For(self, node: ast.For) -> None:
        self._visit_loop(node)

    def visit_AsyncFor(self, node: ast.AsyncFor) -> None:
        self._visit_loop(node)

    def visit_While(self, node: ast.While) -> None:
        self._visit_loop(node)


class MerkleASTIndex:
    """Content-addressed incremental AST index for whole-repository optimization."""

    def __init__(self, cache_path: Optional[str | Path] = None) -> None:
        self.cache_path = Path(cache_path) if cache_path else _DEFAULT_MERKLE_INDEX_PATH
        self._entries: Dict[str, Dict[str, Any]] = {}
        self._load()

    def _load(self) -> None:
        if self.cache_path.exists():
            try:
                data = json.loads(self.cache_path.read_text(encoding="utf-8"))
                if isinstance(data, dict) and isinstance(data.get("entries"), dict):
                    self._entries = data["entries"]
            except Exception:
                self._entries = {}

    def save(self) -> str:
        self.cache_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.cache_path.with_suffix(".tmp")
        payload = {"version": "sota_v9_merkle_ast", "entries": self._entries}
        tmp.write_text(json.dumps(payload, separators=(",", ":"), ensure_ascii=False), encoding="utf-8")
        os.replace(str(tmp), str(self.cache_path))
        return str(self.cache_path)

    @staticmethod
    def _extract_summary(code: str, rel_path: str = "") -> Dict[str, Any]:
        ext = Path(rel_path).suffix.lower() if rel_path else ".py"
        if ext and ext not in (".py", ".pyw"):
            ext_lang_map = {
                ".c": "c", ".h": "c",
                ".cpp": "cpp", ".cc": "cpp", ".cxx": "cpp", ".hpp": "cpp",
                ".js": "js", ".mjs": "js", ".ts": "ts", ".tsx": "ts",
                ".go": "go", ".java": "java", ".rs": "rust",
            }
            if ext in ext_lang_map:
                try:
                    from polyglot_cst_engine import PolyglotCSTEngine
                    res = PolyglotCSTEngine.analyze_cst(code, lang=ext_lang_map[ext])
                    return {
                        "syntax_ok": bool(res.get("syntax_ok", True)),
                        "defs": res.get("defs", []),
                        "calls": res.get("calls", []),
                        "imports": res.get("imports", []),
                        "loop_count": int(res.get("loop_count", 0)),
                        "max_loop_depth": int(res.get("max_loop_depth", 0)),
                        "loc": len(code.splitlines()),
                    }
                except Exception:
                    pass
        try:
            tree = ast.parse(code)
        except SyntaxError:
            return {
                "syntax_ok": False,
                "defs": [],
                "calls": [],
                "imports": [],
                "loop_count": 0,
                "max_loop_depth": 0,
                "loc": len(code.splitlines()),
            }
        v = _ModuleASTVisitor()
        v.visit(tree)
        return {
            "syntax_ok": True,
            "defs": sorted(set(v.defs)),
            "calls": sorted(v.calls),
            "imports": sorted(v.imports),
            "loop_count": v.loop_count,
            "max_loop_depth": v.max_loop_depth,
            "loc": len(code.splitlines()),
        }

    def index_repo(self, files_map: Dict[str, str], persist: bool = True) -> Dict[str, Any]:
        t0 = time.perf_counter_ns()
        hits = 0
        misses = 0
        indexed: Dict[str, Dict[str, Any]] = {}

        for rel_path, content in files_map.items():
            norm_rel = rel_path.replace("\\", "/")
            sha = hashlib.sha256(content.encode("utf-8", errors="replace")).hexdigest()
            cached = self._entries.get(sha)
            if cached is not None:
                hits += 1
                summary = cached
            else:
                misses += 1
                summary = self._extract_summary(content, rel_path=norm_rel)
                self._entries[sha] = summary
            indexed[norm_rel] = {"sha256": sha, **summary}

        # Cap cache growth deterministically while retaining hot entries
        if len(self._entries) > 20000:
            keep_keys = list(self._entries.keys())[-10000:]
            self._entries = {k: self._entries[k] for k in keep_keys}

        if persist and misses > 0:
            self.save()

        elapsed_ms = (time.perf_counter_ns() - t0) / 1e6
        return {
            "files": indexed,
            "total_files": len(files_map),
            "cache_hits": hits,
            "cache_misses": misses,
            "elapsed_ms": round(elapsed_ms, 3),
        }


class HotConeSharder:
    """
    Extracts the ranked N-hop hot dependency cone from a Merkle-indexed repository
    to bound neuro-symbolic search budgets cleanly on large codebases.
    """

    @staticmethod
    def extract_hot_cone(
        index_result: Dict[str, Any],
        entry_rel_path: str,
        max_cone_files: int = 8,
        max_hops: int = 3,
    ) -> Dict[str, Any]:
        files_meta: Dict[str, Dict[str, Any]] = index_result.get("files", {})
        entry_norm = entry_rel_path.replace("\\", "/")

        # Map symbol/stem -> defining modules for fast O(N) edge linking
        stem_to_paths: Dict[str, List[str]] = {}
        def_to_paths: Dict[str, List[str]] = {}
        for rpath, meta in files_meta.items():
            if "test" in Path(rpath).name.lower():
                continue
            stem = Path(rpath).stem
            stem_to_paths.setdefault(stem, []).append(rpath)
            for d in meta.get("defs", ()):
                def_to_paths.setdefault(d, []).append(rpath)

        adj: Dict[str, Set[str]] = {p: set() for p in files_meta}
        for rpath, meta in files_meta.items():
            for imp in meta.get("imports", ()):
                for tgt in stem_to_paths.get(imp, ()):
                    if tgt != rpath:
                        adj[rpath].add(tgt)
            for call in meta.get("calls", ()):
                for tgt in def_to_paths.get(call, ()):
                    if tgt != rpath:
                        adj[rpath].add(tgt)

        # Weighted BFS from entry_norm (and any direct importers if entry missing)
        hop_dist: Dict[str, int] = {}
        q: deque[Tuple[str, int]] = deque()
        if entry_norm in files_meta:
            hop_dist[entry_norm] = 0
            q.append((entry_norm, 0))
        while q:
            cur, d = q.popleft()
            if d >= max_hops:
                continue
            for nxt in sorted(adj.get(cur, ())):
                if nxt not in hop_dist:
                    hop_dist[nxt] = d + 1
                    q.append((nxt, d + 1))

        # Score non-test Python files: reachability weight + loop depth priority
        scored: List[Tuple[float, str]] = []
        for rpath, meta in files_meta.items():
            if "test" in Path(rpath).name.lower() or not rpath.endswith(".py"):
                continue
            dist = hop_dist.get(rpath)
            reach_w = (4.0 / (1.0 + dist)) if dist is not None else 0.1
            loop_w = 1.5 * float(meta.get("max_loop_depth", 0)) + 0.35 * float(meta.get("loop_count", 0))
            in_deg = sum(1 for srcs in adj.values() if rpath in srcs)
            score = round(reach_w * (1.0 + loop_w + 0.25 * min(in_deg, 8)), 4)
            scored.append((score, rpath))

        scored.sort(key=lambda it: (-it[0], it[1]))
        cone = [p for _, p in scored[:max(1, max_cone_files)]]
        return {
            "entry_rel_path": entry_norm,
            "hot_cone_files": cone,
            "hot_cone_scores": {p: s for s, p in scored[:max(1, max_cone_files)]},
            "total_non_test_py": len(scored),
            "cone_count": len(cone),
        }
