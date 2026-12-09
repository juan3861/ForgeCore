#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Memória Associativa Hipocampal PPR para Skills (Fusão AetherMind + ForgeCore — Fase D).

Integra o `HippocampalGraphMemory` (Personalized PageRank com CSR SpMV) do AetherMind
ao `FastScannerAndSkillRunner` do ForgeCore:
  1. Extrai entidades estruturais (nós AST e tokens semânticos) de códigos-alvo e skills.
  2. Constrói o grafo bipartido Features <-> Skills <-> Transições A->B.
  3. Em bibliotecas escaladas (>25 skills), ranqueia por PPR em <1ms quais skills
     (e quais segundos saltos em composição A+B) têm acoplamento estrutural com o código,
     evitando importar e testar centenas de skills irrelevantes.
  4. Reforça sinapses associativas no grafo toda vez que um skill ou composição vence no juiz.
"""

import ast
import json
import os
import re
import sys
from pathlib import Path
from typing import Dict, List, Optional, Set, Tuple

AETHERMIND_ROOT = Path(r"F:\AetherMind_Universal_Reasoning_Engine")
if str(AETHERMIND_ROOT) not in sys.path:
    sys.path.insert(0, str(AETHERMIND_ROOT))

try:
    from memory.hippocampal_graph import HippocampalGraphMemory  # noqa: E402
    HAS_HIPPO = True
except Exception:
    HippocampalGraphMemory = None
    HAS_HIPPO = False

_TOKEN_RE = re.compile(r"\b[a-zA-Z_][a-zA-Z0-9_]{2,24}\b")
_TRIGGERS_RE = re.compile(r"TRIGGERS\s*=\s*\[(.*?)\]", re.DOTALL)
_STR_LIT_RE = re.compile(r"[\"']([^\"'\n]{2,32})[\"']")


def extract_code_features(code: str, lang: str = "python") -> List[str]:
    """Extrai características estruturais determinísticas de um trecho de código."""
    feats: Set[str] = set()
    l = (lang or "python").lower()
    if l in ("python", "python3"):
        try:
            tree = ast.parse(code)
            for node in ast.walk(tree):
                tname = type(node).__name__
                if tname in ("For", "While", "ListComp", "DictComp", "SetComp",
                             "GeneratorExp", "AugAssign", "BinOp", "Subscript",
                             "If", "FunctionDef", "Lambda"):
                    feats.add(f"ast:{tname}")
                elif isinstance(node, ast.Call):
                    if isinstance(node.func, ast.Name):
                        feats.add(f"call:{node.func.id}")
                    elif isinstance(node.func, ast.Attribute):
                        feats.add(f"attr:{node.func.attr}")
                elif isinstance(node, ast.Mult):
                    feats.add("op:Mult")
                elif isinstance(node, ast.Pow):
                    feats.add("op:Pow")
                elif isinstance(node, ast.Add):
                    feats.add("op:Add")
        except SyntaxError:
            pass

    # Sinais lexicais leves (úteis para C/C++/Rust e como complemento em Python)
    for kw in ("for", "while", "range", "sum", "append", "sort", "sorted", "map",
               "cin", "cout", "scanf", "printf", "vector", "unordered_map",
               "malloc", "restrict", "__restrict__", "sync_with_stdio"):
        if kw in code:
            feats.add(f"kw:{kw}")
    return sorted(feats)


def extract_skill_cues(skill_code: str) -> Tuple[List[str], List[str]]:
    """Extrai pistas (triggers positivos e exclusões WHEN_NOT_TO_USE) de um arquivo skill_*.py."""
    cues: Set[str] = set()
    for m in _TRIGGERS_RE.finditer(skill_code):
        for lit in _STR_LIT_RE.findall(m.group(1)):
            cues.add(lit)

    # Também captura literais alfanuméricos relevantes de padrões regex/match
    for lit in _STR_LIT_RE.findall(skill_code):
        for tok in _TOKEN_RE.findall(lit):
            if tok not in ("match", "apply", "code", "python", "TARGET_LANG", "re", "ast"):
                cues.add(f"kw:{tok}")

    # Mapeia padrões AST/lexicais conhecidos presentes na definição do skill
    if "range(" in skill_code or "range\\(" in skill_code:
        cues.add("call:range")
    if "sum(" in skill_code or "sum\\(" in skill_code:
        cues.add("call:sum")
    if "append" in skill_code:
        cues.add("attr:append")
    if "+=" in skill_code or "\\+=" in skill_code:
        cues.add("ast:AugAssign")
    if "for " in skill_code or "for\\s" in skill_code:
        cues.add("ast:For")
        cues.add("kw:for")
    if "while " in skill_code:
        cues.add("ast:While")
        cues.add("kw:while")
    if "ListComp" in skill_code or "[" in skill_code and " for " in skill_code:
        cues.add("ast:ListComp")
    if "cin" in skill_code:
        cues.add("kw:cin")
    if "restrict" in skill_code:
        cues.add("kw:restrict")

    return sorted(cues), []


class SkillPPRMemory:
    """Ponte persistente entre HippocampalGraphMemory (AetherMind) e SkillIndex/Runner."""

    FILENAME = "_ppr_graph.json"

    def __init__(self, skills_dir: str):
        self.dir = skills_dir
        self._graph = HippocampalGraphMemory(damping_factor=0.85, max_iterations=25) if HAS_HIPPO else None
        self._indexed_skills: Dict[str, int] = {}  # skill_name -> mtime_ns
        self._transitions: Dict[str, Dict[str, float]] = {}  # skill_a -> {skill_b: weight}
        self._loaded = False

    def _path(self) -> str:
        return os.path.join(self.dir, self.FILENAME)

    def _ensure_loaded(self) -> None:
        if self._loaded:
            return
        self._loaded = True
        try:
            with open(self._path(), "r", encoding="utf-8") as f:
                data = json.load(f)
            if isinstance(data, dict):
                self._transitions = data.get("transitions") or {}
                if self._graph is not None:
                    for u, nbrs in (data.get("edges") or {}).items():
                        for v, w in nbrs.items():
                            self._graph.add_edge(u, v, weight=float(w), relation="learned")
        except (OSError, ValueError):
            pass

    def save(self) -> None:
        if not self._loaded:
            return
        try:
            os.makedirs(self.dir, exist_ok=True)
            edges_out: Dict[str, Dict[str, float]] = {}
            if self._graph is not None:
                for u, nbrs in self._graph.adj.items():
                    if u.startswith("skill:"):
                        edges_out[u] = dict(nbrs)
            with open(self._path(), "w", encoding="utf-8") as f:
                json.dump({"transitions": self._transitions, "edges": edges_out}, f, indent=2)
        except OSError:
            pass

    def index_skill(self, skill_path: str, cues: Optional[List[str]] = None) -> None:
        """Indexa um arquivo skill_*.py no grafo hipocampal por (mtime_ns)."""
        if self._graph is None:
            return
        self._ensure_loaded()
        name = os.path.basename(skill_path)
        try:
            st = os.stat(skill_path)
            mtime_ns = int(st.st_mtime_ns)
        except OSError:
            return
        if self._indexed_skills.get(name) == mtime_ns:
            return

        if cues is None:
            try:
                src = Path(skill_path).read_text(encoding="utf-8", errors="ignore")
                cues, _ = extract_skill_cues(src)
            except OSError:
                cues = []

        snode = f"skill:{name}"
        self._graph.add_node(snode, name, node_type="skill")
        for cue in cues:
            fnode = f"feat:{cue}" if not cue.startswith(("ast:", "call:", "attr:", "op:", "kw:", "feat:")) else cue
            self._graph.add_node(fnode, cue, node_type="feature")
            self._graph.add_edge(snode, fnode, weight=1.5, relation="triggers")
        self._indexed_skills[name] = mtime_ns

    def rank_skills(self, source_code: str, candidate_names: List[str],
                    lang: str = "python", top_k: Optional[int] = None) -> List[str]:
        """Ranqueia nomes de skills via Personalized PageRank a partir das features do código."""
        if self._graph is None or not candidate_names:
            return candidate_names[:top_k] if top_k else candidate_names
        self._ensure_loaded()
        feats = extract_code_features(source_code, lang=lang)
        if not feats:
            return candidate_names[:top_k] if top_k else candidate_names

        seeds = {f: 1.0 for f in feats if f in self._graph.nodes}
        if not seeds:
            return candidate_names[:top_k] if top_k else candidate_names

        ppr = self._graph.personalized_pagerank(seeds)
        scored = []
        for idx, name in enumerate(candidate_names):
            sc = ppr.get(f"skill:{name}", 0.0)
            scored.append((sc, -idx, name))
        scored.sort(reverse=True)
        ordered = [name for _, _, name in scored]
        return ordered[:top_k] if top_k else ordered

    def predict_next_hops(self, base_skill: str, intermediate_code: str,
                          candidate_names: List[str], lang: str = "python") -> List[str]:
        """Sugere os melhores segundos saltos `B` após `A` combinando transições aprendidas + PPR."""
        if self._graph is None:
            return [n for n in candidate_names if n != base_skill]
        self._ensure_loaded()
        feats = extract_code_features(intermediate_code, lang=lang)
        seeds: Dict[str, float] = {f: 1.0 for f in feats if f in self._graph.nodes}
        base_node = f"skill:{base_skill}"
        if base_node in self._graph.nodes:
            seeds[base_node] = 1.5
        ppr = self._graph.personalized_pagerank(seeds) if seeds else {}
        learned = self._transitions.get(base_skill, {})
        scored = []
        for idx, name in enumerate(candidate_names):
            if name == base_skill:
                continue
            s = ppr.get(f"skill:{name}", 0.0) + 0.5 * float(learned.get(name, 0.0))
            scored.append((s, -idx, name))
        scored.sort(reverse=True)
        return [name for _, _, name in scored]

    def reinforce(self, label: str, source_code: str, lang: str = "python", won: bool = True) -> None:
        """Reforça arestas no grafo hipocampal quando um skill ou cadeia A+B vence no juiz."""
        if self._graph is None or not won:
            return
        self._ensure_loaded()
        parts = [p.strip() for p in str(label).split("+") if p.strip() and not p.startswith("bank:")]
        if not parts:
            return
        feats = extract_code_features(source_code, lang=lang)
        for p in parts:
            snode = f"skill:{p}"
            self._graph.add_node(snode, p, node_type="skill")
            for f in feats:
                self._graph.add_node(f, f, node_type="feature")
                old_w = self._graph.adj[snode].get(f, 1.0)
                self._graph.add_edge(snode, f, weight=min(10.0, old_w + 1.0), relation="won")
        for i in range(len(parts) - 1):
            a, b = parts[i], parts[i + 1]
            self._transitions.setdefault(a, {})
            self._transitions[a][b] = float(self._transitions[a].get(b, 0.0)) + 1.0
            self._graph.add_edge(f"skill:{a}", f"skill:{b}", weight=2.5, relation="composes_to")
        self.save()
