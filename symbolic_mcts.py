#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Pilar 3 (v2): SymbolicMCTS Multi-Geração + MAP-Elites com Migração & Crossover + PRM Híbrido + TextGrad.

Evoluções v2 (100% stdlib, Z3/SymPy opcionais via formal_verifier.py):
  - `SymbolicPRM` -> PRM Híbrido: combina pontuação simbólica determinística,
    `Z3EquivalenceProver` (SymPy->Z3 universal + Z3 BMC cross-module), `PropertyFuzzer`
    e ajuste bayesiano histórico da `TrajectoryMemory` (vitórias vs anti-padrões negativos).
  - `MAPElitesArchive`: migração em anel entre ilhas (`migrate_elites`) e seleção de pares
    complementares (`select_crossover_pair`) para recombinação estrutural real de código.
  - `SymbolicMCTS.search_with_repair`: suporte a múltiplas gerações, crossover explícito
    entre elites e telemetria real de silício (`hw_telemetry_fn`) alimentando `<FEEDBACK>`.
"""

import ast
from collections import OrderedDict
import concurrent.futures
import hashlib
import math
import re
import threading
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Optional, Tuple

from semantic_invariants import InvariantContract, SemanticFlowAnalyzer
from formal_verifier import FormalResult, PropertyFuzzer, Z3EquivalenceProver

try:
    from evolver_cascade import ASTNoveltyJudge
except ImportError:
    ASTNoveltyJudge = None  # type: ignore[assignment]


@dataclass
class PRMVerdict:
    score: float  # 0.0 .. 1.0
    passed: bool
    reasons: List[str]
    complexity_hint: str
    formal_status: str = "INCONCLUSIVE"
    counterexample: Optional[Dict] = None
    memory_prior_delta: float = 0.0
    neural_critic_delta: float = 0.0


class SymbolicPRM:
    """Process Reward Model Híbrido (Simbólico + Z3 BMC/Universal + PropertyFuzzer + Memória Episódica + DPO Critic)."""

    _neural_critic: Optional[Any] = None
    _neural_critic_failed: bool = False

    @classmethod
    def _get_neural_critic(cls) -> Optional[Any]:
        if cls._neural_critic is not None:
            return cls._neural_critic
        if cls._neural_critic_failed:
            return None
        try:
            from online_rl_distiller import DPONeuralCritic

            cls._neural_critic = DPONeuralCritic()
            return cls._neural_critic
        except Exception:
            cls._neural_critic_failed = True
            return None

    @classmethod
    def score_step(
        cls,
        baseline_code: str,
        candidate_code: str,
        contract: InvariantContract,
        lang: str = "python",
        prune_threshold: float = 0.50,
        run_formal: bool = False,
        helper_sources: str = "",
        trajectory_memory: Optional[Any] = None,
        strategy: str = "",
        use_neural_critic: bool = True,
    ) -> PRMVerdict:
        if not candidate_code or not candidate_code.strip():
            return PRMVerdict(0.0, False, ["código vazio"], "O(N)")

        ok_inv, inv_score, inv_reasons = contract.check(candidate_code)
        if not ok_inv:
            return PRMVerdict(round(inv_score * 0.4, 3), False, inv_reasons, "unknown")

        score = 0.50
        reasons = list(inv_reasons)

        base_prof = SemanticFlowAnalyzer.analyze(baseline_code, lang=lang)
        cand_prof = SemanticFlowAnalyzer.analyze(candidate_code, lang=lang)
        base_rank = SemanticFlowAnalyzer.complexity_rank(base_prof.complexity_hint)
        cand_rank = SemanticFlowAnalyzer.complexity_rank(cand_prof.complexity_hint)

        if cand_rank < base_rank or len(cand_prof.bottleneck_tags) < len(base_prof.bottleneck_tags):
            score += 0.25
        else:
            reasons.append(f"complexidade estática não reduziu ({cand_prof.complexity_hint})")

        l = (lang or "python").lower()
        if l in ("python", "python3"):
            try:
                compile(candidate_code, "<prm_smoke>", "exec")
                score += 0.25
            except Exception as e:
                reasons.append(f"compile() falhou: {e}")
        else:
            if "return" in candidate_code or "printf" in candidate_code or "cout" in candidate_code:
                score += 0.25

        # Ajuste bayesiano do PRM Híbrido via TrajectoryMemory (se fornecida)
        prior_delta = 0.0
        if trajectory_memory is not None and hasattr(trajectory_memory, "compute_strategy_prior"):
            try:
                prior_delta = float(
                    trajectory_memory.compute_strategy_prior(
                        lang=l,
                        signature_key=base_prof.signature_key,
                        bottleneck_tags=base_prof.bottleneck_tags,
                        strategy=strategy,
                    )
                )
                score = max(0.0, min(1.0, score + prior_delta))
            except Exception:
                prior_delta = 0.0

        # Crítico Neural DPO em tempo de inferência (online_rl_distiller.DPONeuralCritic)
        neural_delta = 0.0
        if use_neural_critic:
            critic = cls._get_neural_critic()
            if critic is not None:
                try:
                    tags_str = ",".join(map(str, base_prof.bottleneck_tags)) if base_prof.bottleneck_tags else "none"
                    dpo_prompt = (
                        f"[{l}] Otimize função com assinatura `{base_prof.signature_key}` "
                        f"(tags={tags_str}) mantendo equivalência formal."
                    )
                    neural_delta = float(critic.score_delta(dpo_prompt, baseline_code, candidate_code))
                    score = max(0.0, min(1.0, score + neural_delta))
                except Exception:
                    neural_delta = 0.0

        formal_status = "INCONCLUSIVE"
        cex = None
        if run_formal and l in ("python", "python3") and score >= prune_threshold:
            # 1) Prova universal de somatórios (SymPy -> Z3)
            z3_res: FormalResult = Z3EquivalenceProver.prove_summation_universal(baseline_code, candidate_code)
            # 2) Se inconclusivo, tenta Z3 Bounded Model Checking (suporta branches, loops, BitVec, Arrays, cross-module)
            if z3_res.status == "INCONCLUSIVE":
                z3_res = Z3EquivalenceProver.prove_bounded_equivalence(
                    baseline_code,
                    candidate_code,
                    helper_sources=helper_sources,
                )
            if z3_res.status == "COUNTEREXAMPLE":
                formal_status = "COUNTEREXAMPLE"
                cex = z3_res.counterexample
                reasons.append(z3_res.detail)
                score = min(score, 0.35)
            elif z3_res.status == "PROVED":
                formal_status = "PROVED"
                score = min(1.0, score + 0.10)
            else:
                fz_res = PropertyFuzzer.fuzz_python_function(
                    baseline_code,
                    candidate_code,
                    helper_sources=helper_sources,
                )
                formal_status = fz_res.status
                if fz_res.status == "COUNTEREXAMPLE":
                    cex = fz_res.counterexample
                    reasons.append(fz_res.detail)
                    score = min(score, 0.35)
                elif fz_res.status == "PROVED":
                    score = min(1.0, score + 0.05)

        score = round(max(0.0, min(1.0, score)), 3)
        return PRMVerdict(
            score=score,
            passed=(score >= prune_threshold and formal_status != "COUNTEREXAMPLE"),
            reasons=reasons,
            complexity_hint=cand_prof.complexity_hint,
            formal_status=formal_status,
            counterexample=cex,
            memory_prior_delta=round(prior_delta, 4),
            neural_critic_delta=round(neural_delta, 4),
        )


@dataclass
class EliteProgram:
    code: str
    strategy: str
    score: float
    complexity_rank: int
    size_bucket: int
    island_id: int
    verdict: PRMVerdict
    generation: int = 0


class MAPElitesArchive:
    """
    Arquivo Quality-Diversity multi-ilha com migração em anel, deduplicação estrutural
    via `ASTNoveltyJudge` (ou fallback AST stdlib) e seleção de pares de crossover.
    Cada célula `(island_id, complexity_rank, size_bucket)` retém o melhor candidato.
    """

    def __init__(
        self,
        num_islands: int = 3,
        novelty_min_distance: float = 0.08,
        deduplicate_clones: bool = True,
    ):
        self.num_islands = max(1, int(num_islands))
        self.novelty_min_distance = float(novelty_min_distance)
        self.deduplicate_clones = bool(deduplicate_clones)
        self.grid: Dict[Tuple[int, int, int], EliteProgram] = {}
        self.migrations_done: int = 0
        self.clones_rejected: int = 0

    @staticmethod
    def _size_bucket(code: str) -> int:
        n = len(code)
        if n < 250:
            return 0
        if n < 700:
            return 1
        return 2

    @staticmethod
    def _fallback_structural_signature(code: str, lang: str = "python") -> Tuple[str, set]:
        l = (lang or "python").lower()
        if l in ("python", "python3"):
            try:
                tree = ast.parse(code)

                class _Norm(ast.NodeTransformer):
                    def __init__(self) -> None:
                        self.mapping: Dict[str, str] = {}
                        self.counter = 0

                    def _norm_id(self, name: str) -> str:
                        if name in ("range", "len", "sum", "min", "max", "int", "float", "str", "list", "set", "dict", "enumerate", "zip", "abs", "True", "False", "None"):
                            return name
                        if name not in self.mapping:
                            self.mapping[name] = f"v{self.counter}"
                            self.counter += 1
                        return self.mapping[name]

                    def visit_Name(self, node: ast.Name) -> ast.AST:
                        return ast.copy_location(ast.Name(id=self._norm_id(node.id), ctx=node.ctx), node)

                    def visit_arg(self, node: ast.arg) -> ast.AST:
                        return ast.copy_location(ast.arg(arg=self._norm_id(node.arg), annotation=node.annotation), node)

                    def visit_FunctionDef(self, node: ast.FunctionDef) -> ast.AST:
                        self.generic_visit(node)
                        return node

                norm_tree = _Norm().visit(tree)
                ast.fix_missing_locations(norm_tree)
                types = [type(n).__name__ for n in ast.walk(norm_tree)]
                bigrams = {(types[i], types[i + 1]) for i in range(len(types) - 1)}
                return ast.dump(norm_tree, include_attributes=False), bigrams
            except SyntaxError:
                pass
        cleaned = re.sub(r"//[^\n]*|/\*.*?\*/|#[^\n]*", "", code, flags=re.DOTALL)
        cleaned = re.sub(r"\s+", " ", cleaned).strip()
        toks = re.findall(r"[A-Za-z_]\w*|\d+|[^\s\w]", cleaned)
        bigrams = {(toks[i], toks[i + 1]) for i in range(max(0, len(toks) - 1))}
        return cleaned, bigrams

    @classmethod
    def check_novelty_against(
        cls,
        code: str,
        archive_codes: List[str],
        lang: str = "python",
        min_distance: float = 0.08,
    ) -> Tuple[bool, float]:
        if not archive_codes:
            return True, 1.0

        judge_cls = ASTNoveltyJudge
        if judge_cls is None:
            try:
                from evolver_cascade import ASTNoveltyJudge as _LateJudge

                judge_cls = _LateJudge
            except ImportError:
                judge_cls = None

        if judge_cls is not None:
            try:
                judge = judge_cls()
                return judge.is_novel(code, archive_codes, lang=lang, min_distance=min_distance)
            except Exception:
                pass

        cand_sig, cand_bg = cls._fallback_structural_signature(code, lang=lang)
        best_min_dist = 1.0
        for other in archive_codes:
            other_sig, other_bg = cls._fallback_structural_signature(other, lang=lang)
            if cand_sig == other_sig:
                return False, 0.0
            union = len(cand_bg | other_bg)
            dist = 1.0 - (len(cand_bg & other_bg) / union) if union > 0 else 0.0
            if dist < best_min_dist:
                best_min_dist = dist
        return best_min_dist >= min_distance, round(best_min_dist, 4)

    def check_novelty(self, code: str, lang: str = "python") -> Tuple[bool, float]:
        archive_codes = [e.code for e in self.grid.values()]
        return self.check_novelty_against(
            code,
            archive_codes,
            lang=lang,
            min_distance=self.novelty_min_distance,
        )

    def add(
        self,
        code: str,
        strategy: str,
        verdict: PRMVerdict,
        island_id: int = 0,
        generation: int = 0,
        lang: str = "python",
    ) -> bool:
        if self.deduplicate_clones and self.grid:
            is_novel, _ = self.check_novelty(code, lang=lang)
            if not is_novel:
                self.clones_rejected += 1
                return False

        c_rank = SemanticFlowAnalyzer.complexity_rank(verdict.complexity_hint)
        bucket = self._size_bucket(code)
        isl = island_id % self.num_islands
        key = (isl, c_rank, bucket)
        cur = self.grid.get(key)
        if cur is None or (verdict.score, verdict.neural_critic_delta) > (
            cur.score,
            cur.verdict.neural_critic_delta,
        ):
            self.grid[key] = EliteProgram(
                code=code,
                strategy=strategy,
                score=verdict.score,
                complexity_rank=c_rank,
                size_bucket=bucket,
                island_id=isl,
                verdict=verdict,
                generation=generation,
            )
            return True
        return False

    def migrate_elites(self, migration_rate: float = 0.35) -> int:
        """
        Migração em anel entre ilhas (`island i -> (i + 1) % num_islands`),
        espalhando elites de alta pontuação sem apagar nichos de complexidade distintos.
        """
        if self.num_islands < 2 or not self.grid:
            return 0
        migrated = 0
        snapshot = list(self.grid.values())
        for isl in range(self.num_islands):
            isl_elites = sorted(
                [e for e in snapshot if e.island_id == isl],
                key=lambda e: (e.score, e.verdict.neural_critic_delta, -e.complexity_rank),
                reverse=True,
            )
            if not isl_elites:
                continue
            k = max(1, int(math.ceil(len(isl_elites) * migration_rate)))
            dst_isl = (isl + 1) % self.num_islands
            for elite in isl_elites[:k]:
                dst_key = (dst_isl, elite.complexity_rank, elite.size_bucket)
                cur_dst = self.grid.get(dst_key)
                if cur_dst is None or (elite.score, elite.verdict.neural_critic_delta) > (
                    cur_dst.score,
                    cur_dst.verdict.neural_critic_delta,
                ):
                    self.grid[dst_key] = EliteProgram(
                        code=elite.code,
                        strategy=f"{elite.strategy}[mig:{isl}->{dst_isl}]",
                        score=elite.score,
                        complexity_rank=elite.complexity_rank,
                        size_bucket=elite.size_bucket,
                        island_id=dst_isl,
                        verdict=elite.verdict,
                        generation=elite.generation,
                    )
                    migrated += 1
        self.migrations_done += migrated
        return migrated

    def select_crossover_pair(self) -> Optional[Tuple[EliteProgram, EliteProgram]]:
        """Seleciona 2 elites distintos e complementares (ex.: menor complexidade vs menor código/outra ilha)."""
        unique_by_code: Dict[str, EliteProgram] = {}
        for e in self.grid.values():
            prev = unique_by_code.get(e.code)
            if prev is None or (e.score, e.verdict.neural_critic_delta) > (
                prev.score,
                prev.verdict.neural_critic_delta,
            ):
                unique_by_code[e.code] = e
        elites = list(unique_by_code.values())
        if len(elites) < 2:
            return None
        elites.sort(
            key=lambda e: (e.score, e.verdict.neural_critic_delta, -e.complexity_rank, -e.size_bucket),
            reverse=True,
        )
        parent_a = elites[0]
        # Escolhe parent_b maximizando complementaridade (complexidade, tamanho ou ilha distinta)
        parent_b = max(
            elites[1:],
            key=lambda e: (
                1 if e.island_id != parent_a.island_id else 0,
                1 if e.size_bucket != parent_a.size_bucket else 0,
                1 if e.complexity_rank != parent_a.complexity_rank else 0,
                e.score,
                e.verdict.neural_critic_delta,
            ),
        )
        return parent_a, parent_b

    def top_elites(self, k: int = 3) -> List[EliteProgram]:
        elites = sorted(
            self.grid.values(),
            key=lambda e: (e.score, e.verdict.neural_critic_delta, -e.complexity_rank, -e.size_bucket),
            reverse=True,
        )
        return elites[:k]

    def summary_stats(self) -> Dict[str, int]:
        islands_active = len({e.island_id for e in self.grid.values()})
        return {
            "cells_filled": len(self.grid),
            "islands_active": islands_active,
            "migrations_done": self.migrations_done,
            "clones_rejected": self.clones_rejected,
        }

    def save_checkpoint(self, path: str = r"F:\tools\forge_core\.memory\map_elites_checkpoint.json") -> str:
        """Persist MAP-Elites grid atomically (`tmp` -> `os.replace`) across sessions."""
        import json as _json
        import os as _os

        _os.makedirs(_os.path.dirname(path), exist_ok=True)
        payload = {
            "num_islands": self.num_islands,
            "novelty_min_distance": self.novelty_min_distance,
            "deduplicate_clones": self.deduplicate_clones,
            "migrations_done": self.migrations_done,
            "clones_rejected": self.clones_rejected,
            "cells": [
                {
                    "key": list(k),
                    "code": e.code,
                    "strategy": e.strategy,
                    "score": e.score,
                    "complexity_rank": e.complexity_rank,
                    "size_bucket": e.size_bucket,
                    "island_id": e.island_id,
                    "generation": e.generation,
                    "verdict": {
                        "score": e.verdict.score,
                        "passed": e.verdict.passed,
                        "reasons": list(e.verdict.reasons),
                        "complexity_hint": e.verdict.complexity_hint,
                        "formal_status": e.verdict.formal_status,
                        "counterexample": e.verdict.counterexample,
                        "memory_prior_delta": e.verdict.memory_prior_delta,
                        "neural_critic_delta": e.verdict.neural_critic_delta,
                    },
                }
                for k, e in self.grid.items()
            ],
        }
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            _json.dump(payload, fh, indent=2, ensure_ascii=False)
        _os.replace(tmp, path)
        return path

    @classmethod
    def load_checkpoint(cls, path: str = r"F:\tools\forge_core\.memory\map_elites_checkpoint.json") -> "MAPElitesArchive":
        """Loads a saved MAP-Elites archive from disk, or returns a fresh archive if absent."""
        import json as _json
        import os as _os

        if not _os.path.exists(path):
            return cls()
        with open(path, "r", encoding="utf-8") as fh:
            data = _json.load(fh)
        archive = cls(
            num_islands=int(data.get("num_islands", 3)),
            novelty_min_distance=float(data.get("novelty_min_distance", 0.08)),
            deduplicate_clones=bool(data.get("deduplicate_clones", True)),
        )
        archive.migrations_done = int(data.get("migrations_done", 0))
        archive.clones_rejected = int(data.get("clones_rejected", 0))
        for cell in data.get("cells", []):
            k_list = cell["key"]
            key = (int(k_list[0]), int(k_list[1]), int(k_list[2]))
            vd = cell["verdict"]
            verdict = PRMVerdict(
                score=float(vd["score"]),
                passed=bool(vd["passed"]),
                reasons=list(vd.get("reasons", [])),
                complexity_hint=str(vd.get("complexity_hint", "O(N)")),
                formal_status=str(vd.get("formal_status", "INCONCLUSIVE")),
                counterexample=vd.get("counterexample"),
                memory_prior_delta=float(vd.get("memory_prior_delta", 0.0)),
                neural_critic_delta=float(vd.get("neural_critic_delta", 0.0)),
            )
            archive.grid[key] = EliteProgram(
                code=cell["code"],
                strategy=cell["strategy"],
                score=float(cell["score"]),
                complexity_rank=int(cell["complexity_rank"]),
                size_bucket=int(cell["size_bucket"]),
                island_id=int(cell["island_id"]),
                verdict=verdict,
                generation=int(cell.get("generation", 0)),
            )
        return archive


@dataclass
class MCTSNode:
    code: str
    strategy: str
    depth: int = 0
    parent: Optional["MCTSNode"] = None
    children: List["MCTSNode"] = field(default_factory=list)
    visits: int = 0
    value: float = 0.0
    prm: Optional[PRMVerdict] = None
    gradient_feedback: str = ""

    def uct(self, exploration_weight: float = 1.414) -> float:
        parent_visits = self.parent.visits if self.parent else 1
        exploit = self.value / (self.visits + 1e-8)
        explore = exploration_weight * math.sqrt(math.log(max(1, parent_visits) + 1) / (self.visits + 1e-8))
        return exploit + explore


class SymbolicMCTS:
    """
    Motor de raciocínio em árvore multi-geração (`UCT + MAP-Elites Migração/Crossover + Hybrid PRM + TextGrad`).
    """

    def __init__(
        self,
        exploration_weight: float = 1.414,
        prune_threshold: float = 0.50,
        max_depth: int = 2,
        num_islands: int = 3,
        use_neural_critic: bool = True,
        novelty_min_distance: float = 0.08,
    ):
        self.exploration_weight = exploration_weight
        self.prune_threshold = prune_threshold
        self.max_depth = max(1, int(max_depth))
        self.use_neural_critic = bool(use_neural_critic)
        self.novelty_min_distance = float(novelty_min_distance)
        self.archive = MAPElitesArchive(
            num_islands=num_islands,
            novelty_min_distance=self.novelty_min_distance,
        )

    @staticmethod
    def build_textual_gradient(
        objective: str,
        failed_code: str,
        verdict: PRMVerdict,
        hw_hint: str = "",
    ) -> str:
        """Gera gradiente textual estilo TextGrad incluindo contra-exemplos formais e telemetria real de silício."""
        issues = "; ".join(verdict.reasons) if verdict.reasons else "nenhuma redução assintótica detectada"
        cex_line = f"Contra-exemplo formal: {verdict.counterexample}\n" if verdict.counterexample else ""
        hw_line = f"Telemetria real de hardware/memória: {hw_hint}\n" if hw_hint else ""
        return (
            "<OBJECTIVE_FUNCTION>\n"
            f"{objective}\n"
            "</OBJECTIVE_FUNCTION>\n"
            "<FEEDBACK>\n"
            f"O PRM Híbrido pontuou este passo em {verdict.score:.2f}/1.00 "
            f"(complexidade: {verdict.complexity_hint}, formal: {verdict.formal_status}, "
            f"dpo_delta: {verdict.neural_critic_delta:+.4f}).\n"
            f"Falhas detectadas: {issues}.\n"
            f"{cex_line}{hw_line}"
            "Reescreva preservando assinatura, entradas e tipo de retorno, corrigindo exatamente as falhas acima.\n"
            "</FEEDBACK>"
        )

    @staticmethod
    def build_crossover_prompt(parent_a: EliteProgram, parent_b: EliteProgram, lang: str = "python") -> str:
        fence = {"c": "c", "cpp": "cpp", "rust": "rust"}.get((lang or "python").lower(), "python")
        return (
            "<MAP_ELITES_CROSSOVER>\n"
            f"Combine as melhores propriedades estruturais de dois elites complementares ({fence.upper()}):\n"
            f"- Elite A (ilha {parent_a.island_id}, complexidade {parent_a.verdict.complexity_hint}, score {parent_a.score:.2f}):\n"
            f"```{fence}\n{parent_a.code}\n```\n"
            f"- Elite B (ilha {parent_b.island_id}, complexidade {parent_b.verdict.complexity_hint}, score {parent_b.score:.2f}):\n"
            f"```{fence}\n{parent_b.code}\n```\n"
            "Produza um candidato filho que preserve 100% da semântica e supere ambos em velocidade e concisão.\n"
            "</MAP_ELITES_CROSSOVER>"
        )

    def rank_and_prune(
        self,
        baseline_code: str,
        candidates: List[Tuple[str, str]],
        lang: str = "python",
        run_formal: bool = False,
        helper_sources: str = "",
        trajectory_memory: Optional[Any] = None,
        use_neural_critic: Optional[bool] = None,
    ) -> Tuple[List[Tuple[str, str, PRMVerdict]], List[Tuple[str, str, PRMVerdict]]]:
        contract = SemanticFlowAnalyzer.build_contract(baseline_code, lang=lang)
        root = MCTSNode(code=baseline_code, strategy="root", depth=0)
        passed: List[Tuple[str, str, PRMVerdict]] = []
        pruned: List[Tuple[str, str, PRMVerdict]] = []
        use_nc = self.use_neural_critic if use_neural_critic is None else bool(use_neural_critic)

        def _eval_one(args: Tuple[int, str, str]) -> Tuple[int, str, str, PRMVerdict]:
            idx, strat, cand = args
            verdict = SymbolicPRM.score_step(
                baseline_code,
                cand,
                contract,
                lang=lang,
                prune_threshold=self.prune_threshold,
                run_formal=run_formal,
                helper_sources=helper_sources,
                trajectory_memory=trajectory_memory,
                strategy=strat,
                use_neural_critic=use_nc,
            )
            return idx, strat, cand, verdict

        if len(candidates) >= 2:
            with concurrent.futures.ThreadPoolExecutor(max_workers=min(4, len(candidates))) as ex:
                evaluated = list(ex.map(_eval_one, [(i, s, c) for i, (s, c) in enumerate(candidates)]))
        else:
            evaluated = [_eval_one((i, s, c)) for i, (s, c) in enumerate(candidates)]

        for idx, strat, cand, verdict in evaluated:
            node = MCTSNode(code=cand, strategy=strat, depth=1, parent=root, prm=verdict)
            root.children.append(node)
            self._backpropagate(node, verdict.score)
            if verdict.passed:
                self.archive.add(cand, strat, verdict, island_id=idx, generation=0, lang=lang)
                passed.append((strat, cand, verdict))
            else:
                pruned.append((strat, cand, verdict))

        passed.sort(key=lambda item: (item[2].score, item[2].neural_critic_delta), reverse=True)
        return passed, pruned

    def search_with_repair(
        self,
        baseline_code: str,
        initial_candidates: List[Tuple[str, str]],
        repair_fn: Callable[[str, str], str],
        lang: str = "python",
        max_repairs: int = 1,
        max_depth: Optional[int] = None,
        run_formal: bool = True,
        generations: int = 1,
        crossover_fn: Optional[Callable[[str, str, str], str]] = None,
        helper_sources: str = "",
        trajectory_memory: Optional[Any] = None,
        hw_telemetry_fn: Optional[Callable[[str, str], str]] = None,
        use_neural_critic: Optional[bool] = None,
    ) -> List[Tuple[str, str]]:
        """
        Busca em árvore MCTS multi-geração + MAP-Elites (migração + crossover + AST novelty) + PRM Híbrido + TextGrad.
        """
        depth_limit = max(1, int(max_depth if max_depth is not None else self.max_depth))
        num_gens = max(1, int(generations))
        use_nc = self.use_neural_critic if use_neural_critic is None else bool(use_neural_critic)
        contract = SemanticFlowAnalyzer.build_contract(baseline_code, lang=lang)
        root = MCTSNode(code=baseline_code, strategy="root", depth=0)
        self.archive = MAPElitesArchive(
            num_islands=self.archive.num_islands,
            novelty_min_distance=self.novelty_min_distance,
        )

        all_nodes: List[MCTSNode] = []
        seen_node_codes: List[str] = []
        novel_flags: List[bool] = []
        for _idx, (_strat, cand) in enumerate(initial_candidates):
            is_novel_cand = True
            if seen_node_codes and cand:
                is_novel_cand, _ = MAPElitesArchive.check_novelty_against(
                    cand,
                    seen_node_codes,
                    lang=lang,
                    min_distance=self.novelty_min_distance,
                )
            novel_flags.append(is_novel_cand)
            if cand:
                seen_node_codes.append(cand)

        def _speculative_eval(item: Tuple[int, Tuple[str, str], bool]) -> Tuple[int, str, str, bool, PRMVerdict]:
            idx, (strat, cand), is_novel = item
            v = SymbolicPRM.score_step(
                baseline_code,
                cand,
                contract,
                lang=lang,
                prune_threshold=self.prune_threshold,
                run_formal=(run_formal and is_novel),
                helper_sources=helper_sources,
                trajectory_memory=trajectory_memory,
                strategy=strat,
                use_neural_critic=use_nc,
            )
            return idx, strat, cand, is_novel, v

        work_items = [(i, sc, nv) for i, (sc, nv) in enumerate(zip(initial_candidates, novel_flags))]
        if len(work_items) >= 2:
            with concurrent.futures.ThreadPoolExecutor(max_workers=min(4, len(work_items))) as ex:
                spec_results = list(ex.map(_speculative_eval, work_items))
        else:
            spec_results = [_speculative_eval(w) for w in work_items]

        for idx, strat, cand, is_novel_cand, v in spec_results:
            if not is_novel_cand:
                v.reasons.append("AST structural clone deduplicated")
            node = MCTSNode(code=cand, strategy=strat, depth=1, parent=root, prm=v)
            root.children.append(node)
            all_nodes.append(node)
            self._backpropagate(node, v.score)
            if v.passed:
                self.archive.add(cand, strat, v, island_id=idx, generation=0, lang=lang)

        repairs_done = 0
        for gen in range(num_gens):
            if gen > 0:
                self.archive.migrate_elites(migration_rate=0.35)
                # Passo explícito de crossover estrutural entre elites complementares
                if crossover_fn is not None and repairs_done < max_repairs:
                    pair = self.archive.select_crossover_pair()
                    if pair is not None:
                        pa, pb = pair
                        x_prompt = self.build_crossover_prompt(pa, pb, lang=lang)
                        child_code = crossover_fn(pa.code, pb.code, x_prompt)
                        repairs_done += 1
                        if child_code:
                            is_novel_child, _ = MAPElitesArchive.check_novelty_against(
                                child_code,
                                seen_node_codes,
                                lang=lang,
                                min_distance=self.novelty_min_distance,
                            )
                            vx = SymbolicPRM.score_step(
                                baseline_code,
                                child_code,
                                contract,
                                lang=lang,
                                prune_threshold=self.prune_threshold,
                                run_formal=(run_formal and is_novel_child),
                                helper_sources=helper_sources,
                                trajectory_memory=trajectory_memory,
                                strategy=f"crossover:g{gen}",
                                use_neural_critic=use_nc,
                            )
                            xnode = MCTSNode(
                                code=child_code,
                                strategy=f"MAP-Elites-Crossover[g{gen}]",
                                depth=2,
                                parent=root,
                                prm=vx,
                                gradient_feedback=x_prompt,
                            )
                            root.children.append(xnode)
                            all_nodes.append(xnode)
                            seen_node_codes.append(child_code)
                            self._backpropagate(xnode, vx.score)
                            if vx.passed:
                                self.archive.add(
                                    child_code,
                                    xnode.strategy,
                                    vx,
                                    island_id=gen + 1,
                                    generation=gen,
                                    lang=lang,
                                )

            for cur_depth in range(2, depth_limit + 1):
                if repairs_done >= max_repairs:
                    break
                passed_now = [n for n in all_nodes if n.prm and n.prm.passed]
                if sum(1 for n in passed_now if n.prm and n.prm.score >= 0.95) >= 2:
                    break

                candidates_to_expand = [
                    n for n in all_nodes
                    if n.depth == cur_depth - 1 and n.prm and (not n.prm.passed or n.prm.score < 0.95)
                ]
                if not candidates_to_expand:
                    break

                selected = max(candidates_to_expand, key=lambda n: n.uct(self.exploration_weight))
                hw_hint = ""
                if hw_telemetry_fn is not None and selected.prm.formal_status != "COUNTEREXAMPLE":
                    try:
                        hw_hint = hw_telemetry_fn(baseline_code, selected.code) or ""
                    except Exception:
                        hw_hint = ""

                elites = self.archive.top_elites(1)
                if elites and elites[0].code != selected.code:
                    elite_note = (
                        f"Referência de elite (complexidade {elites[0].verdict.complexity_hint}, "
                        f"score {elites[0].score:.2f}) disponível para combinar a melhor estrutura."
                    )
                    hw_hint = f"{hw_hint} | {elite_note}".strip(" |")

                grad = self.build_textual_gradient(
                    "Reduzir complexidade assintótica e ciclos reais de CPU, eliminando contra-exemplos formais.",
                    selected.code,
                    selected.prm,
                    hw_hint=hw_hint,
                )
                fixed_code = repair_fn(selected.code, grad)
                repairs_done += 1
                if fixed_code:
                    is_novel_fix, _ = MAPElitesArchive.check_novelty_against(
                        fixed_code,
                        seen_node_codes,
                        lang=lang,
                        min_distance=self.novelty_min_distance,
                    )
                    v2 = SymbolicPRM.score_step(
                        baseline_code,
                        fixed_code,
                        contract,
                        lang=lang,
                        prune_threshold=self.prune_threshold,
                        run_formal=(run_formal and is_novel_fix),
                        helper_sources=helper_sources,
                        trajectory_memory=trajectory_memory,
                        strategy=f"{selected.strategy}[g{gen}-d{cur_depth}]",
                        use_neural_critic=use_nc,
                    )
                    child = MCTSNode(
                        code=fixed_code,
                        strategy=f"{selected.strategy} [MCTS-g{gen}-d{cur_depth}-TextGrad]",
                        depth=cur_depth,
                        parent=selected,
                        prm=v2,
                        gradient_feedback=grad,
                    )
                    selected.children.append(child)
                    all_nodes.append(child)
                    seen_node_codes.append(fixed_code)
                    self._backpropagate(child, v2.score)
                    if v2.passed:
                        self.archive.add(
                            fixed_code,
                            child.strategy,
                            v2,
                            island_id=cur_depth + gen,
                            generation=gen,
                            lang=lang,
                        )

        elites_out = [
            (e.strategy, e.code, (e.score, e.verdict.neural_critic_delta))
            for e in self.archive.top_elites(6)
        ]
        seen_codes = {c for _, c, _ in elites_out}
        for n in all_nodes:
            if n.prm and n.prm.passed and n.code not in seen_codes:
                if self.archive.deduplicate_clones and seen_codes:
                    novel_out, _ = MAPElitesArchive.check_novelty_against(
                        n.code,
                        list(seen_codes),
                        lang=lang,
                        min_distance=self.novelty_min_distance,
                    )
                    if not novel_out:
                        continue
                elites_out.append((n.strategy, n.code, (n.prm.score, n.prm.neural_critic_delta)))
                seen_codes.add(n.code)
        elites_out.sort(key=lambda x: x[2], reverse=True)
        return [(s, c) for s, c, _ in elites_out]

    @staticmethod
    def _backpropagate(node: Optional[MCTSNode], value: float) -> None:
        cur = node
        while cur is not None:
            cur.visits += 1
            cur.value += value
            cur = cur.parent


if __name__ == "__main__":
    import json

    base_py = (
        "def sum_sq(n):\n"
        "    total = 0\n"
        "    for i in range(n):\n"
        "        total += i * i\n"
        "    return total\n"
    )
    cand_fast = (
        "def sum_sq(n):\n"
        "    return (n - 1) * n * (2 * n - 1) // 6\n"
    )
    cand_fast_clone = (
        "def sum_sq(limit_n):\n"
        "    return (limit_n - 1) * limit_n * (2 * limit_n - 1) // 6\n"
    )
    cand_slow = (
        "def sum_sq(n):\n"
        "    acc = 0\n"
        "    for k in range(n):\n"
        "        acc += k * k\n"
        "    return acc\n"
    )

    mcts = SymbolicMCTS(prune_threshold=0.50, use_neural_critic=True)
    passed, pruned = mcts.rank_and_prune(
        base_py,
        [("closed_form", cand_fast), ("clone_renamed", cand_fast_clone), ("still_slow", cand_slow)],
        lang="python",
        run_formal=False,
    )
    assert len(passed) >= 2, f"Expected >=2 passed, got {passed}"
    stats = mcts.archive.summary_stats()
    assert stats["clones_rejected"] >= 1, f"Expected structural AST clone rejection, got {stats}"
    top_strat, _, top_verdict = passed[0]
    assert -0.10 <= top_verdict.neural_critic_delta <= 0.10
    print(
        json.dumps(
            {
                "passed": [
                    {
                        "strategy": s,
                        "score": v.score,
                        "neural_critic_delta": v.neural_critic_delta,
                        "complexity": v.complexity_hint,
                    }
                    for s, _, v in passed
                ],
                "archive_stats": stats,
            },
            indent=2,
            ensure_ascii=False,
        )
    )
