#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Minerador Offline de Skills e Cartões Estruturados (Fase D — EffiSkill + ForgeCore).

Diferença proposital sobre o EffiSkill (execution-free): cada skill minerado só entra
na biblioteca após passar pelo gate de especificidade (negatives/ + WHEN_NOT_TO_USE),
pelo watchdog e pelo juiz A-B-B-A em execução real.

Além de gerar arquivos `skill_*.py` com metadados de cartão (`TRIGGERS`, `WHEN_NOT_TO_USE`),
indexa automaticamente cada skill no grafo hipocampal PPR (`SkillPPRMemory`).
"""

import ast
import os
import re
from pathlib import Path
from typing import Dict, List, Optional, Tuple


_CARD_TEMPLATE = '''# Skill Card gerado pelo SkillMiner (Fase D)
TARGET_LANG = {lang!r}
SKILL_NAME = {name!r}
TRIGGERS = {triggers!r}
WHEN_NOT_TO_USE = {when_not!r}
EXPECTED_EFFECT = {effect!r}

import re as _re
{extra_imports}

{body}
'''


BUILTIN_MINED_CARDS: List[Dict] = [
    {
        "name": "builtin_sum_range_closed",
        "lang": "python",
        "triggers": ["sum(", "range("],
        "when_not": ["step", "while ", "yield"],
        "effect": "O(N) sum(range(...)) -> O(1) fórmula de Gauss",
        "extra_imports": "import ast as _ast",
        "body": '''def _find_sum_range(tree):
    for node in _ast.walk(tree):
        if (isinstance(node, _ast.Call)
                and isinstance(node.func, _ast.Name) and node.func.id == "sum"
                and len(node.args) == 1
                and isinstance(node.args[0], _ast.Call)
                and isinstance(node.args[0].func, _ast.Name)
                and node.args[0].func.id == "range"
                and len(node.args[0].args) in (1, 2)):
            return node
    return None

def match(code: str) -> bool:
    if any(bad in code for bad in WHEN_NOT_TO_USE):
        return False
    try:
        return _find_sum_range(_ast.parse(code)) is not None
    except SyntaxError:
        return False

class _SumRangeRewriter(_ast.NodeTransformer):
    def visit_Call(self, node):
        self.generic_visit(node)
        if (isinstance(node.func, _ast.Name) and node.func.id == "sum"
                and len(node.args) == 1
                and isinstance(node.args[0], _ast.Call)
                and isinstance(node.args[0].func, _ast.Name)
                and node.args[0].func.id == "range"):
            args = node.args[0].args
            if len(args) == 1:
                n_src = _ast.unparse(args[0])
                expr = f"(max(0, ({n_src}) - 1) * max(0, ({n_src}))) // 2"
                return _ast.parse(expr, mode="eval").body
            if len(args) == 2:
                a_src, b_src = _ast.unparse(args[0]), _ast.unparse(args[1])
                expr = f"(max(0, ({b_src}) - ({a_src})) * (({a_src}) + ({b_src}) - 1)) // 2"
                return _ast.parse(expr, mode="eval").body
        return node

def apply(code: str) -> str:
    try:
        tree = _ast.parse(code)
    except SyntaxError:
        return code
    new_tree = _SumRangeRewriter().visit(tree)
    _ast.fix_missing_locations(new_tree)
    return _ast.unparse(new_tree)
''',
        "sample": "def run_benchmark():\n    return sum(range(1, 200001))\n",
    },
    {
        "name": "builtin_membership_set_hoist",
        "lang": "python",
        "triggers": ["for ", " in ", "range("],
        "when_not": ["dict(", ".keys()"],
        "effect": "Converte busca linear repetida O(N*M) em lista literal para set O(1)",
        "extra_imports": "import ast as _ast",
        "body": '''def _find_list_membership(tree):
    for node in _ast.walk(tree):
        if isinstance(node, (_ast.For, _ast.While)):
            for sub in _ast.walk(node):
                if (isinstance(sub, _ast.Compare)
                        and len(sub.ops) == 1
                        and isinstance(sub.ops[0], (_ast.In, _ast.NotIn))
                        and isinstance(sub.comparators[0], _ast.Name)):
                    return sub.comparators[0].id
    return None

def match(code: str) -> bool:
    if any(bad in code for bad in WHEN_NOT_TO_USE):
        return False
    try:
        tree = _ast.parse(code)
    except SyntaxError:
        return False
    var = _find_list_membership(tree)
    if not var:
        return False
    # Confirma que `var` nasce como list(...) ou literal de lista antes do laço
    for node in _ast.walk(tree):
        if isinstance(node, _ast.Assign) and len(node.targets) == 1:
            t = node.targets[0]
            if isinstance(t, _ast.Name) and t.id == var:
                if isinstance(node.value, _ast.List) or (
                    isinstance(node.value, _ast.Call)
                    and isinstance(node.value.func, _ast.Name)
                    and node.value.func.id == "list"
                ):
                    return True
    return False

def apply(code: str) -> str:
    try:
        tree = _ast.parse(code)
    except SyntaxError:
        return code
    var = _find_list_membership(tree)
    if not var:
        return code
    changed = False
    class _ToSet(_ast.NodeTransformer):
        def visit_Assign(self, node):
            nonlocal changed
            if (len(node.targets) == 1 and isinstance(node.targets[0], _ast.Name)
                    and node.targets[0].id == var):
                if (isinstance(node.value, _ast.Call)
                        and isinstance(node.value.func, _ast.Name)
                        and node.value.func.id == "list"):
                    node.value = _ast.Call(func=_ast.Name(id="set", ctx=_ast.Load()),
                                           args=node.value.args, keywords=[])
                    changed = True
                elif isinstance(node.value, _ast.List):
                    node.value = _ast.Call(func=_ast.Name(id="set", ctx=_ast.Load()),
                                           args=[node.value], keywords=[])
                    changed = True
            return node
    new_tree = _ToSet().visit(tree)
    if not changed:
        return code
    _ast.fix_missing_locations(new_tree)
    return _ast.unparse(new_tree)
''',
        "sample": (
            "def run_benchmark():\n"
            "    pool = list(range(5000))\n"
            "    hits = 0\n"
            "    for q in range(4000, 5200):\n"
            "        if q in pool:\n"
            "            hits += 1\n"
            "    return hits\n"
        ),
    },
]


class OfflineSkillMiner:
    """Minera, empacota em Skill Cards e valida empiricamente antes de gravar na biblioteca."""

    def __init__(self, orchestrator, skills_dir: Optional[str] = None):
        self.orch = orchestrator
        self.skills_dir = skills_dir or orchestrator.scanner.skills_dir

    def mine_cards(self, cards: Optional[List[Dict]] = None,
                   prefix: str = "skill_9000_mined") -> List[Tuple[str, bool, str]]:
        """Renderiza, valida no corpus negativo + juiz A-B-B-A e registra no grafo PPR."""
        cards = BUILTIN_MINED_CARDS if cards is None else cards
        results: List[Tuple[str, bool, str]] = []
        os.makedirs(self.skills_dir, exist_ok=True)

        for idx, card in enumerate(cards):
            fname = f"{prefix}_{idx}_{card['name']}.py"
            fpath = os.path.join(self.skills_dir, fname)
            content = _CARD_TEMPLATE.format(
                lang=card["lang"],
                name=card["name"],
                triggers=card["triggers"],
                when_not=card["when_not"],
                effect=card["effect"],
                extra_imports=card.get("extra_imports", ""),
                body=card["body"],
            )
            safe, reason = self.orch.watchdog.inspect_code(content)
            if not safe:
                results.append((fname, False, f"watchdog: {reason}"))
                continue

            with open(fpath, "w", encoding="utf-8") as f:
                f.write(content)

            ok, detail = self.orch.distiller._validate_skill(
                fpath, card["sample"], lang=card["lang"]
            )
            if not ok:
                try:
                    os.replace(fpath, fpath + ".rejected")
                except OSError:
                    pass
                results.append((fname, False, detail))
                continue

            # Registra no grafo hipocampal PPR e no SkillIndex
            self.orch.scanner.ppr_memory.index_skill(fpath, cues=card["triggers"])
            self.orch.scanner.ppr_memory.save()
            results.append((fname, True, detail))
        return results
