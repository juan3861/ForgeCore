#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
SOTA v7 — Pilar 1: Alocador Econômico de Atenção (Expected Improvement + Exaustão Local).

Generaliza o modelo matemático do `economic_policy.py` do rotor-seed para qualquer
repositório/função arbitrária (zero tabela hardcoded):
    EI(target) = (headroom(target) * success_prior(target) * novelty(target)) / compute_cost(target)

Invariantes:
  - I-NULL compliant: avaliações `observed=False` não contaminam `attempts` nem reduzem prior.
  - Saturação local (`EXHAUSTED_LOCAL`): após tentativas repetidas sem ganho (`best_speedup < 1.03`),
    reduz prioridade em 92% (`* 0.08`) para migrar esforço para outro hotspot do repositório.
  - Persistência atômica `.tmp -> os.replace` em JSON.
"""

from __future__ import annotations

import ast
import json
import os
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple


DEFAULT_ECONOMIC_STATE = Path(r"F:\tools\forge_core\.memory\economic_attention_state.json")


def _estimate_ast_headroom(code: str) -> Dict[str, Any]:
    """Estima headroom teórico/empírico em [0.15, 0.98] diretamente via AST."""
    if not code or not code.strip():
        return {"headroom": 0.15, "max_loop_depth": 0, "functions": 0, "has_recursion": False}
    try:
        tree = ast.parse(code)
    except SyntaxError:
        return {"headroom": 0.25, "max_loop_depth": 0, "functions": 0, "has_recursion": False}

    func_names = {n.name for n in ast.walk(tree) if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))}
    max_depth = 0
    membership_in_loop = 0
    has_recursion = False

    def _walk(node: ast.AST, loop_depth: int, cur_fn: Optional[str]) -> None:
        nonlocal max_depth, membership_in_loop, has_recursion
        next_depth = loop_depth
        if isinstance(node, (ast.For, ast.AsyncFor, ast.While, ast.ListComp, ast.SetComp, ast.DictComp, ast.GeneratorExp)):
            next_depth += 1
            if next_depth > max_depth:
                max_depth = next_depth
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            cur_fn = node.name
        if loop_depth > 0 and isinstance(node, ast.Compare):
            if any(isinstance(op, (ast.In, ast.NotIn)) for op in node.ops):
                membership_in_loop += 1
        if cur_fn and isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == cur_fn:
            has_recursion = True
        for child in ast.iter_child_nodes(node):
            _walk(child, next_depth, cur_fn)

    _walk(tree, 0, None)

    headroom = 0.20
    if max_depth >= 2:
        headroom = 0.92
    elif max_depth == 1:
        headroom = 0.72
    if membership_in_loop > 0:
        headroom = min(0.98, headroom + 0.14)
    if has_recursion:
        headroom = max(headroom, 0.78)
    return {
        "headroom": round(min(0.98, max(0.15, headroom)), 4),
        "max_loop_depth": max_depth,
        "membership_in_loop": membership_in_loop,
        "has_recursion": has_recursion,
        "functions": len(func_names),
    }


def compute_exhaustion_score(
    fn_state: Dict[str, Any],
    strategy_pool_size: int = 5,
) -> Tuple[float, str]:
    """Calcula `(exhaustion_score, status)` a partir de tentativas OBSERVADAS."""
    attempts = int(fn_state.get("attempts", 0) or 0)
    promotions = int(fn_state.get("promotions", 0) or 0)
    best_speedup = float(fn_state.get("best_speedup", 1.0) or 1.0)
    strategies_tried = set(fn_state.get("strategies_tried") or [])

    if promotions > 0:
        if attempts - promotions >= 5 and best_speedup < 1.03:
            return round(min(1.0, 0.6 + (attempts - promotions - 4) * 0.1), 3), "EXHAUSTED_LOCAL"
        return 0.0, "PROMOTED_ACTIVE"

    if attempts >= 6 and promotions == 0 and best_speedup < 1.03:
        return round(min(1.0, 0.5 + (attempts - 5) * 0.1), 3), "EXHAUSTED_LOCAL"

    if strategy_pool_size > 0 and len(strategies_tried) >= strategy_pool_size and best_speedup < 1.05:
        return 0.9, "EXHAUSTED_LOCAL"

    return round(min(0.8, attempts * 0.08), 3), "ACTIVE"


class EconomicAttentionAllocator:
    """Alocador econômico multi-arquivo baseado em Expected Improvement + Exaustão."""

    def __init__(
        self,
        state_path: Optional[str | Path] = None,
        persist: bool = True,
    ) -> None:
        self.state_path = Path(state_path) if state_path else DEFAULT_ECONOMIC_STATE
        self.persist = bool(persist)
        self.state = self._load_state()

    def _load_state(self) -> Dict[str, Any]:
        if self.persist and self.state_path.exists():
            try:
                data = json.loads(self.state_path.read_text(encoding="utf-8"))
                if isinstance(data, dict) and isinstance(data.get("targets"), dict):
                    return data
            except Exception:
                pass
        return {"targets": {}, "global_cycles": 0, "unobserved_cycles": 0, "last_updated": time.time()}

    def save_state(self) -> None:
        if not self.persist:
            return
        self.state["last_updated"] = time.time()
        self.state_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.state_path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.state, indent=2, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, self.state_path)

    def _ensure_target(self, target_id: str) -> Dict[str, Any]:
        return self.state["targets"].setdefault(
            target_id,
            {
                "attempts": 0,
                "promotions": 0,
                "unobserved_attempts": 0,
                "best_speedup": 1.0,
                "strategies_tried": [],
                "exhaustion_score": 0.0,
                "status": "ACTIVE",
                "last_speedup": 1.0,
                "last_reason": "",
            },
        )

    def score_target(
        self,
        target_id: str,
        code: str,
        trajectory_memory: Any = None,
        runtime_cost_ms: Optional[float] = None,
        strategy_pool_size: int = 5,
    ) -> Dict[str, Any]:
        t_state = self._ensure_target(target_id)
        ast_prof = _estimate_ast_headroom(code)
        headroom = float(ast_prof["headroom"])

        attempts = int(t_state.get("attempts", 0) or 0)
        promotions = int(t_state.get("promotions", 0) or 0)
        if trajectory_memory is not None and attempts == 0:
            # Incorpora prior Bayesiano leve do histórico observado
            try:
                obs = [
                    r for r in getattr(trajectory_memory, "records", [])
                    if r.get("observed", True) is not False and r.get("outcome") != "unmeasured"
                ]
                promotions += sum(1 for r in obs if r.get("outcome") == "win" and target_id in str(r.get("signature_key", "")))
                attempts += sum(1 for r in obs if target_id in str(r.get("signature_key", "")))
            except Exception:
                pass

        success_prior = (1.0 + promotions) / (2.0 + attempts)

        tried = set(t_state.get("strategies_tried") or [])
        pool_sz = max(1, int(strategy_pool_size))
        novelty = max(0.15, (pool_sz - min(pool_sz, len(tried))) / pool_sz)

        cost = 1.0
        if runtime_cost_ms is not None and runtime_cost_ms > 0:
            cost = max(0.35, min(4.0, float(runtime_cost_ms) / 50.0))

        exhaustion, status = compute_exhaustion_score(t_state, strategy_pool_size=pool_sz)
        t_state["exhaustion_score"] = exhaustion
        t_state["status"] = status

        raw_ei = (headroom * success_prior * novelty) / cost
        ei = raw_ei * 0.08 if status == "EXHAUSTED_LOCAL" else raw_ei

        return {
            "target": target_id,
            "ei": round(ei, 6),
            "raw_ei": round(raw_ei, 6),
            "headroom": headroom,
            "success_prior": round(success_prior, 4),
            "novelty": round(novelty, 4),
            "compute_cost": round(cost, 4),
            "exhaustion_score": exhaustion,
            "status": status,
            "exhausted": status == "EXHAUSTED_LOCAL",
            "attempts": int(t_state.get("attempts", 0) or 0),
            "promotions": int(t_state.get("promotions", 0) or 0),
            "best_speedup": float(t_state.get("best_speedup", 1.0) or 1.0),
            "ast_profile": ast_prof,
        }

    def rank_repo_targets(
        self,
        files_map: Dict[str, str],
        trajectory_memory: Any = None,
        runtime_costs_ms: Optional[Dict[str, float]] = None,
        strategy_pool_size: int = 5,
    ) -> List[Dict[str, Any]]:
        costs = runtime_costs_ms or {}
        scored = [
            self.score_target(
                rel,
                files_map[rel],
                trajectory_memory=trajectory_memory,
                runtime_cost_ms=costs.get(rel),
                strategy_pool_size=strategy_pool_size,
            )
            for rel in sorted(files_map)
        ]
        # Alvos ativos primeiro por EI decrescente; exaustos ficam na cauda
        scored.sort(key=lambda item: (1 if item["exhausted"] else 0, -item["ei"], item["target"]))
        return scored

    def record_outcome(
        self,
        target_id: str,
        strategy_tag: str,
        promoted: bool,
        speedup: Optional[float],
        observed: bool = True,
        reason: str = "",
        strategy_pool_size: int = 5,
    ) -> Dict[str, Any]:
        """Registra resultado respeitando estritamente I-NULL (não-observado não penaliza)."""
        t_state = self._ensure_target(target_id)
        if not observed or speedup is None:
            t_state["unobserved_attempts"] = int(t_state.get("unobserved_attempts", 0) or 0) + 1
            t_state["last_reason"] = reason or "NAO_OBSERVADO"
            self.state["unobserved_cycles"] = int(self.state.get("unobserved_cycles", 0) or 0) + 1
            self.save_state()
            return dict(t_state)

        sp = float(speedup)
        t_state["attempts"] = int(t_state.get("attempts", 0) or 0) + 1
        if promoted:
            t_state["promotions"] = int(t_state.get("promotions", 0) or 0) + 1
        if sp > float(t_state.get("best_speedup", 1.0) or 1.0):
            t_state["best_speedup"] = round(sp, 4)
        if strategy_tag and strategy_tag not in t_state["strategies_tried"]:
            t_state["strategies_tried"].append(strategy_tag)
        t_state["last_speedup"] = round(sp, 4)
        t_state["last_reason"] = reason

        exh, st = compute_exhaustion_score(t_state, strategy_pool_size=strategy_pool_size)
        t_state["exhaustion_score"] = exh
        t_state["status"] = st
        self.state["global_cycles"] = int(self.state.get("global_cycles", 0) or 0) + 1
        self.save_state()
        return dict(t_state)
