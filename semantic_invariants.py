#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Fase B: Análise Semântica Profunda & Síntese de Invariantes (InvariantContract).

100% stdlib (ast, re, dataclasses) para operar no núcleo do ForgeCore sem dependências externas.
Extrai assinatura semântica, profundidade de laços, recursão, dependências de símbolos e gera
contratos verificáveis automaticamente antes e durante a busca de raciocínio (PRM Simbólico).
"""

import ast
import re
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Set, Tuple


@dataclass
class SemanticProfile:
    lang: str
    max_loop_depth: int
    has_recursion: bool
    has_double_recursion: bool
    complexity_hint: str  # "O(1)" | "O(N)" | "O(N*sqrt(N))" | "O(N^2)" | "O(2^N)"
    entry_func: Optional[str]
    defined_funcs: List[str] = field(default_factory=list)
    required_globals: List[str] = field(default_factory=list)
    bottleneck_tags: List[str] = field(default_factory=list)
    signature_key: str = ""


@dataclass
class InvariantContract:
    lang: str
    entry_func: Optional[str]
    preserved_funcs: List[str]
    baseline_ast_dump: str
    baseline_complexity_rank: int
    forbidden_imports: Set[str] = field(
        default_factory=lambda: {"numpy", "scipy", "pandas", "torch", "os", "sys", "subprocess", "socket"}
    )

    def check(self, candidate_code: str) -> Tuple[bool, float, List[str]]:
        """
        Avalia o candidato contra os invariantes estáticos.
        Retorna (ok, score_0_to_1, reasons).
        """
        if not candidate_code or not candidate_code.strip():
            return False, 0.0, ["código vazio"]

        reasons: List[str] = []
        l = (self.lang or "python").lower()
        if l in ("python", "python3"):
            try:
                tree = ast.parse(candidate_code)
            except SyntaxError as e:
                return False, 0.0, [f"SyntaxError: {e}"]

            # Checa imports proibidos
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    for a in node.names:
                        mod = a.name.split(".")[0]
                        if mod in self.forbidden_imports:
                            reasons.append(f"import proibido `{mod}`")
                elif isinstance(node, ast.ImportFrom):
                    mod = (node.module or "").split(".")[0]
                    if mod in self.forbidden_imports:
                        reasons.append(f"from-import proibido `{mod}`")

            if reasons:
                return False, 0.15, reasons

            cand_funcs = {n.name for n in tree.body if isinstance(n, ast.FunctionDef)}
            if self.entry_func and self.entry_func not in cand_funcs:
                return False, 0.2, [f"ponto de entrada `{self.entry_func}` ausente"]

            # Verifica eco estrutural
            if self.baseline_ast_dump and ast.dump(tree) == self.baseline_ast_dump:
                return False, 0.25, ["AST estruturalmente idêntica ao baseline (eco)"]

            cand_prof = SemanticFlowAnalyzer.analyze(candidate_code, lang="python")
            cand_rank = SemanticFlowAnalyzer.complexity_rank(cand_prof.complexity_hint)
            score = 0.75
            if cand_rank < self.baseline_complexity_rank:
                score = 1.0
            elif cand_rank == self.baseline_complexity_rank:
                score = 0.70
            else:
                reasons.append(
                    f"complexidade piorou ({cand_prof.complexity_hint})"
                )
                score = 0.45

            return True, score, reasons

        # C / C++
        stripped = re.sub(
            r'//[^\n]*|/\*.*?\*/|"(?:\\.|[^"\\])*"|\'(?:\\.|[^\'\\])*\'',
            " ",
            candidate_code,
            flags=re.DOTALL,
        )
        stack: List[str] = []
        pairs = {")": "(", "}": "{", "]": "["}
        for ch in stripped:
            if ch in "({[":
                stack.append(ch)
            elif ch in ")}]":
                if not stack or stack[-1] != pairs[ch]:
                    return False, 0.0, [f"delimitador '{ch}' desbalanceado"]
                stack.pop()
        if stack:
            return False, 0.0, [f"delimitadores abertos: {stack}"]

        if self.entry_func and f"{self.entry_func}(" not in stripped:
            return False, 0.2, [f"função `{self.entry_func}` ausente"]

        cand_prof = SemanticFlowAnalyzer.analyze(candidate_code, lang=l)
        cand_rank = SemanticFlowAnalyzer.complexity_rank(cand_prof.complexity_hint)
        score = 1.0 if cand_rank < self.baseline_complexity_rank else 0.75
        return True, score, reasons


class SemanticFlowAnalyzer:
    """Analisador semântico estático para Python e C/C++."""

    _COMPLEXITY_ORDER = {
        "O(1)": 1,
        "O(N)": 2,
        "O(N log N)": 3,
        "O(N*sqrt(N))": 4,
        "O(N^2)": 5,
        "O(N^3+)": 6,
        "O(2^N)": 7,
    }

    @classmethod
    def complexity_rank(cls, hint: str) -> int:
        return cls._COMPLEXITY_ORDER.get(hint, 3)

    @classmethod
    def analyze(cls, code: str, lang: str = "python") -> SemanticProfile:
        l = (lang or "python").lower()
        if l in ("python", "python3"):
            return cls._analyze_python(code)
        return cls._analyze_c_cpp(code, l)

    @classmethod
    def build_contract(cls, baseline_code: str, lang: str = "python") -> InvariantContract:
        prof = cls.analyze(baseline_code, lang=lang)
        base_dump = ""
        if (lang or "python").lower() in ("python", "python3"):
            try:
                base_dump = ast.dump(ast.parse(baseline_code))
            except SyntaxError:
                pass
        return InvariantContract(
            lang=lang,
            entry_func=prof.entry_func,
            preserved_funcs=list(prof.defined_funcs),
            baseline_ast_dump=base_dump,
            baseline_complexity_rank=cls.complexity_rank(prof.complexity_hint),
        )

    @classmethod
    def _loop_depth_py(cls, node: ast.AST, cur: int = 0) -> int:
        best = cur
        for child in ast.iter_child_nodes(node):
            inc = 1 if isinstance(child, (ast.For, ast.While, ast.AsyncFor)) else 0
            best = max(best, cls._loop_depth_py(child, cur + inc))
        return best

    @classmethod
    def _analyze_python(cls, code: str) -> SemanticProfile:
        try:
            tree = ast.parse(code)
        except SyntaxError:
            return SemanticProfile(
                lang="python",
                max_loop_depth=0,
                has_recursion=False,
                has_double_recursion=False,
                complexity_hint="O(N)",
                entry_func=None,
                signature_key="py:syntax_error",
            )

        funcs = [n for n in tree.body if isinstance(n, ast.FunctionDef)]
        func_names = [f.name for f in funcs]
        entry = next((n for n in ("run_benchmark", "solve", "main") if n in func_names), None)
        if entry is None and func_names:
            entry = func_names[-1]

        max_depth = cls._loop_depth_py(tree)
        has_rec = False
        has_double_rec = False
        has_dp_multi_arg_rec = False
        for fn in funcs:
            calls = [
                c for c in ast.walk(fn)
                if isinstance(c, ast.Call) and isinstance(c.func, ast.Name) and c.func.id == fn.name
            ]
            if calls:
                has_rec = True
            if len(calls) >= 2:
                has_double_rec = True
                if len(fn.args.args) >= 2:
                    has_dp_multi_arg_rec = True

        # Detecta variáveis inicializadas como string vazia para checar concatenação quadrática
        str_vars: Set[str] = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Assign) and isinstance(node.value, ast.Constant) and isinstance(node.value.value, str):
                for t in node.targets:
                    if isinstance(t, ast.Name):
                        str_vars.add(t.id)

        tags: List[str] = []
        for node in ast.walk(tree):
            if isinstance(node, ast.For):
                for sub in ast.walk(node):
                    if (
                        isinstance(sub, ast.AugAssign)
                        and isinstance(sub.op, ast.Add)
                        and isinstance(sub.target, ast.Name)
                        and (
                            sub.target.id in str_vars
                            or (isinstance(sub.value, ast.Constant) and isinstance(sub.value.value, str))
                        )
                    ):
                        tags.append("quadratic_string_concat")
                    if isinstance(sub, ast.Compare) and any(isinstance(op, (ast.In, ast.NotIn)) for op in sub.ops):
                        tags.append("linear_membership_in_loop")
                    if isinstance(sub, ast.Call) and isinstance(sub.func, ast.Attribute):
                        if sub.func.attr in ("count", "index"):
                            tags.append(f"linear_{sub.func.attr}_in_loop")
                    if isinstance(sub, ast.Call) and isinstance(sub.func, ast.Name):
                        if sub.func.id == "sum" and sub.args and isinstance(sub.args[0], ast.Subscript):
                            if isinstance(sub.args[0].slice, ast.Slice):
                                tags.append("prefix_slice_sum_in_loop")
                        elif sub.func.id in ("max", "min", "sorted"):
                            tags.append(f"invariant_{sub.func.id}_in_loop")

        src_low = code
        if "%" in src_low and re.search(r"\b\w+\s*\*\s*\w+\s*<=", src_low):
            tags.append("trial_division_primes")
        elif "% d == 0" in src_low or "% k == 0" in src_low:
            tags.append("divisor_scan")
        if re.search(r"\[\s*i\s*\]\s*==\s*\w+\[\s*j\s*\]", src_low):
            tags.append("equal_pairs_nested")
        if has_dp_multi_arg_rec:
            tags.append("dp_overlapping_subproblems")
        elif has_double_rec:
            tags.append("double_recursion")
        if re.search(r"\b(?:adj|graph|edges)\b", src_low) and max_depth >= 2:
            tags.append("graph_repeated_traversal")

        if has_double_rec or has_dp_multi_arg_rec:
            comp = "O(2^N)"
        elif max_depth >= 3:
            comp = "O(N^3+)"
        elif "trial_division_primes" in tags:
            comp = "O(N*sqrt(N))"
        elif max_depth == 2 or any(
            t in tags for t in (
                "linear_membership_in_loop", "linear_count_in_loop", "linear_index_in_loop",
                "prefix_slice_sum_in_loop", "divisor_scan", "equal_pairs_nested",
                "quadratic_string_concat", "graph_repeated_traversal"
            )
        ):
            comp = "O(N^2)"
        elif max_depth == 1:
            comp = "O(N)"
        else:
            comp = "O(1)"

        tags = list(dict.fromkeys(tags))
        sig = f"py:d{max_depth}:{'rec2:' if has_double_rec else ''}{'+'.join(sorted(tags)) or comp}"
        return SemanticProfile(
            lang="python",
            max_loop_depth=max_depth,
            has_recursion=has_rec,
            has_double_recursion=has_double_rec,
            complexity_hint=comp,
            entry_func=entry,
            defined_funcs=func_names,
            bottleneck_tags=tags,
            signature_key=sig,
        )

    @classmethod
    def _analyze_c_cpp(cls, code: str, lang: str) -> SemanticProfile:
        stripped = re.sub(
            r'//[^\n]*|/\*.*?\*/|"(?:\\.|[^"\\])*"|\'(?:\\.|[^\'\\])*\'',
            " ",
            code,
            flags=re.DOTALL,
        )
        loop_kw = len(re.findall(r"\b(?:for|while)\s*\(", stripped))
        has_trial = bool(re.search(r"\b\w+\s*\*\s*\w+\s*<=\s*\w+", stripped) and "%" in stripped)
        has_pairs = bool(re.search(r"\[\s*i\s*\]\s*==\s*\w+\[\s*j\s*\]", stripped))
        has_endl = "endl" in stripped

        tags: List[str] = []
        if has_trial:
            tags.append("trial_division_primes")
        if has_pairs:
            tags.append("equal_pairs_nested")
        if has_endl:
            tags.append("cpp_endl_flush")

        entry = "main" if re.search(r"\b(?:int|signed|void)\s+main\s*\(", stripped) else None
        if has_trial:
            comp = "O(N*sqrt(N))"
        elif has_pairs or loop_kw >= 2:
            comp = "O(N^2)"
        elif loop_kw == 1:
            comp = "O(N)"
        else:
            comp = "O(1)"

        sig = f"{lang}:l{loop_kw}:{'+'.join(sorted(tags)) or comp}"
        return SemanticProfile(
            lang=lang,
            max_loop_depth=min(3, loop_kw),
            has_recursion=False,
            has_double_recursion=False,
            complexity_hint=comp,
            entry_func=entry,
            defined_funcs=[entry] if entry else [],
            bottleneck_tags=tags,
            signature_key=sig,
        )
