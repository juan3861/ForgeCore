#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Neuro-Symbolic Self-Correction Autonomy Engine (`autonomous_loop.py`).

100% Python stdlib at top-level, integrating:
  - `formal_verifier.py` (`Z3EquivalenceProver`, `PropertyFuzzer`, `FormalResult`)
  - `semantic_invariants.py` (`SemanticFlowAnalyzer`, `InvariantContract`)
  - `symbolic_mcts.py` (`SymbolicMCTS`, `SymbolicPRM`, `PRMVerdict`)
  - `trajectory_memory.py` (`TrajectoryMemory`)
  - `hw_telemetry.py` (`HWTelemetry`)
  - `mechanical_bank.py` (`propose`)

Components:
  1. `LyapunovConvergenceTracker`: Computes a formal Lyapunov energy function
     `E(step) = w_comp * complexity_rank + w_cex * counterexample_count + w_hw * (1.0 / max(cycle_speedup, 0.1))`
     across unbounded self-correction iterations, detecting fixed-point convergence
     (`PROVED` + energy below target threshold), oscillation/divergence, and triggering
     automatic reversible checkpoint rollback to the lowest-energy valid state when a
     mutation degrades semantics or energy.
  2. `AccumulatedConstraintSynthesizer`: Collects every counterexample returned by
     `Z3EquivalenceProver` (universal summation + bounded model checking) and
     `PropertyFuzzer` across iterations into an ever-growing formal regression barrier
     (`accumulated_test_vectors` + Z3 exclusion clauses) so the self-correction loop
     can never regress to a previously refuted bug.
  3. `NeuroSymbolicAutonomyLoop`: Runs an autonomous multi-cycle self-correction loop
     (`run_until_converged`) combining `mechanical_bank`, `SymbolicMCTS` + `TextGrad`
     repair, and custom `proposer_fn`, verifying against `AccumulatedConstraintSynthesizer`
     and `HWTelemetry.compare_python_hw`, recording wins and anti-patterns in
     `TrajectoryMemory`, and returning a `ConvergenceReport` dataclass.
"""

import ast
import copy
import inspect
import os
import re
import sys
import tempfile
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Optional, Tuple

# Ensure local imports from F:\tools\forge_core work regardless of CWD
_THIS_DIR = os.path.dirname(os.path.abspath(__file__))
if _THIS_DIR not in sys.path:
    sys.path.insert(0, _THIS_DIR)

from formal_verifier import FormalResult, PropertyFuzzer, Z3EquivalenceProver
from hw_telemetry import HWTelemetry
import mechanical_bank
from semantic_invariants import InvariantContract, SemanticFlowAnalyzer
from symbolic_mcts import PRMVerdict, SymbolicMCTS, SymbolicPRM
from trajectory_memory import TrajectoryMemory


@dataclass
class ConvergenceReport:
    converged: bool
    iterations_run: int
    initial_energy: float
    final_energy: float
    energy_trace: List[float]
    formal_status: str
    cycle_speedup: float
    accumulated_constraints_count: int
    best_code: str
    rollbacks_triggered: int


@dataclass
class LyapunovCheckpoint:
    step: int
    code: str
    energy: float
    complexity_rank: int
    counterexample_count: int
    cycle_speedup: float
    formal_status: str
    strategy: str = "baseline"


class LyapunovConvergenceTracker:
    """
    Tracks the formal Lyapunov energy function across self-correction iterations:
        E(step) = w_comp * complexity_rank + w_cex * counterexample_count + w_hw * (1.0 / max(cycle_speedup, 0.1))
    Enforces monotonic energy descent on accepted states, detects fixed-point convergence,
    identifies oscillation/divergence, and executes reversible checkpoint rollbacks when a
    candidate degrades semantics or increases energy.
    """

    def __init__(
        self,
        w_comp: float = 1.0,
        w_cex: float = 5.0,
        w_hw: float = 2.0,
        target_energy: Optional[float] = None,
        target_speedup: float = 1.25,
        target_complexity_rank: int = 1,
        epsilon: float = 1e-6,
    ):
        self.w_comp = float(w_comp)
        self.w_cex = float(w_cex)
        self.w_hw = float(w_hw)
        self.target_speedup = max(0.1, float(target_speedup))
        self.target_complexity_rank = max(1, int(target_complexity_rank))
        if target_energy is not None:
            self.target_energy = float(target_energy)
        else:
            # Default threshold corresponding to target_complexity_rank, 0 counterexamples, and target_speedup
            self.target_energy = (
                self.w_comp * self.target_complexity_rank
                + self.w_hw * (1.0 / max(self.target_speedup, 0.1))
            )
        self.epsilon = float(epsilon)

        self.raw_energy_history: List[float] = []
        self.monotonic_energy_trace: List[float] = []
        self.checkpoints: List[LyapunovCheckpoint] = []
        self.best_checkpoint: Optional[LyapunovCheckpoint] = None
        self.rollbacks_triggered: int = 0
        self.consecutive_divergences: int = 0

    def compute_energy(
        self,
        complexity_rank: int,
        counterexample_count: int,
        cycle_speedup: float,
    ) -> float:
        eff_speedup = max(float(cycle_speedup), 0.1)
        energy = (
            self.w_comp * float(complexity_rank)
            + self.w_cex * float(counterexample_count)
            + self.w_hw * (1.0 / eff_speedup)
        )
        return round(energy, 6)

    def initialize_baseline(
        self,
        code: str,
        complexity_rank: int,
        cycle_speedup: float = 1.0,
        formal_status: str = "INCONCLUSIVE",
    ) -> float:
        e0 = self.compute_energy(
            complexity_rank=complexity_rank,
            counterexample_count=0,
            cycle_speedup=cycle_speedup,
        )
        cp = LyapunovCheckpoint(
            step=0,
            code=code,
            energy=e0,
            complexity_rank=complexity_rank,
            counterexample_count=0,
            cycle_speedup=cycle_speedup,
            formal_status=formal_status,
            strategy="baseline",
        )
        self.checkpoints = [cp]
        self.best_checkpoint = cp
        self.raw_energy_history = [e0]
        self.monotonic_energy_trace = [e0]
        self.rollbacks_triggered = 0
        self.consecutive_divergences = 0
        return e0

    def record_step(
        self,
        step: int,
        code: str,
        complexity_rank: int,
        counterexample_count: int,
        cycle_speedup: float,
        formal_status: str,
        strategy: str = "",
    ) -> Tuple[bool, float, LyapunovCheckpoint]:
        """
        Evaluates a candidate step against the Lyapunov energy barrier.
        If `counterexample_count > 0`, `formal_status == "COUNTEREXAMPLE"`, or energy
        increases compared to `best_checkpoint`, triggers an automatic reversible
        rollback to `best_checkpoint` so the effective system state energy is
        monotonically non-increasing.
        Returns `(accepted, effective_energy, active_checkpoint)`.
        """
        cand_energy = self.compute_energy(
            complexity_rank=complexity_rank,
            counterexample_count=counterexample_count,
            cycle_speedup=cycle_speedup,
        )
        self.raw_energy_history.append(cand_energy)

        if self.best_checkpoint is None:
            cp = LyapunovCheckpoint(
                step=step,
                code=code,
                energy=cand_energy,
                complexity_rank=complexity_rank,
                counterexample_count=counterexample_count,
                cycle_speedup=cycle_speedup,
                formal_status=formal_status,
                strategy=strategy,
            )
            self.checkpoints.append(cp)
            self.best_checkpoint = cp
            self.monotonic_energy_trace.append(cand_energy)
            return True, cand_energy, cp

        semantically_broken = (
            counterexample_count > 0 or formal_status == "COUNTEREXAMPLE"
        )
        energy_degraded = cand_energy > (self.best_checkpoint.energy + self.epsilon)

        # Also accept if energy is equal/lower and formal status upgraded to PROVED
        strictly_better = (
            not semantically_broken
            and (
                cand_energy < (self.best_checkpoint.energy - self.epsilon)
                or (
                    cand_energy <= self.best_checkpoint.energy + self.epsilon
                    and formal_status == "PROVED"
                    and self.best_checkpoint.formal_status != "PROVED"
                )
            )
        )

        if semantically_broken or energy_degraded or not strictly_better:
            # Trigger reversible checkpoint rollback to lowest-energy valid state
            self.rollbacks_triggered += 1
            self.consecutive_divergences += 1
            restored = self.rollback_to_best()
            self.monotonic_energy_trace.append(restored.energy)
            return False, restored.energy, restored

        # Candidate improved the Lyapunov energy without semantic violation
        self.consecutive_divergences = 0
        cp = LyapunovCheckpoint(
            step=step,
            code=code,
            energy=cand_energy,
            complexity_rank=complexity_rank,
            counterexample_count=0,
            cycle_speedup=cycle_speedup,
            formal_status=formal_status,
            strategy=strategy,
        )
        self.checkpoints.append(cp)
        self.best_checkpoint = cp
        self.monotonic_energy_trace.append(cand_energy)
        return True, cand_energy, cp

    def rollback_to_best(self) -> LyapunovCheckpoint:
        """Restores the lowest-energy valid checkpoint."""
        if self.best_checkpoint is None:
            raise RuntimeError("No valid checkpoint available for rollback")
        return self.best_checkpoint

    def is_oscillating_or_diverging(self, window: int = 3) -> bool:
        """Detects energy oscillation or repeated consecutive rollbacks/divergence."""
        if self.consecutive_divergences >= window:
            return True
        if len(self.raw_energy_history) >= 4:
            r = self.raw_energy_history[-4:]
            # Up-down-up or up-up-up pattern in raw proposed energies
            if (r[1] > r[0] and r[2] < r[1] and r[3] > r[2]) or (
                r[1] > r[0] and r[2] > r[1] and r[3] > r[2]
            ):
                return True
        return False

    def has_converged(self) -> bool:
        """
        Fixed-point convergence condition:
          - Best state is formally `PROVED`
          - Best state has 0 counterexamples
          - Best state's Lyapunov energy is at or below `target_energy`
          - Best state's cycle speedup meets or exceeds `target_speedup`
        """
        if self.best_checkpoint is None:
            return False
        return (
            self.best_checkpoint.formal_status == "PROVED"
            and self.best_checkpoint.counterexample_count == 0
            and self.best_checkpoint.energy <= (self.target_energy + self.epsilon)
            and self.best_checkpoint.cycle_speedup >= (self.target_speedup - self.epsilon)
        )


class AccumulatedConstraintSynthesizer:
    """
    Collects every counterexample returned by `Z3EquivalenceProver` (universal summation +
    bounded model checking) and `PropertyFuzzer` across iterations into an ever-growing
    formal regression barrier (`accumulated_test_vectors` + `z3_exclusion_clauses`) so
    the self-correction loop can never regress to a previously refuted bug.
    """

    def __init__(self):
        self.accumulated_test_vectors: List[Dict[str, Any]] = []
        self.z3_exclusion_clauses: List[str] = []
        self.refuted_code_hashes: List[int] = []

    @property
    def count(self) -> int:
        return len(self.accumulated_test_vectors)

    def record_counterexample(
        self,
        cex: Optional[Dict[str, Any]],
        source: str = "Z3",
        detail: str = "",
        refuted_code: str = "",
    ) -> bool:
        """
        Adds a newly discovered counterexample to `accumulated_test_vectors` and
        synthesizes a formal Z3 exclusion clause into `z3_exclusion_clauses`.
        Returns True if a new constraint was added.
        """
        if refuted_code:
            h = hash(refuted_code.strip())
            if h not in self.refuted_code_hashes:
                self.refuted_code_hashes.append(h)

        norm_cex: Dict[str, Any] = {}
        if isinstance(cex, dict) and cex:
            norm_cex = dict(cex)
        elif detail:
            norm_cex = {"detail": detail[:160]}
        else:
            norm_cex = {"source": source, "idx": len(self.accumulated_test_vectors)}

        entry = {
            "source": source,
            "vector": norm_cex,
            "detail": detail[:200],
        }

        # Deduplicate by (source, vector)
        for existing in self.accumulated_test_vectors:
            if existing["vector"] == norm_cex:
                return False

        self.accumulated_test_vectors.append(entry)
        clause = self._synthesize_z3_clause(norm_cex, source=source)
        if clause and clause not in self.z3_exclusion_clauses:
            self.z3_exclusion_clauses.append(clause)
        return True

    @staticmethod
    def _synthesize_z3_clause(vector: Dict[str, Any], source: str = "Z3") -> str:
        """Synthesizes a symbolic Z3 exclusion/verification clause from a counterexample vector."""
        terms: List[str] = []
        for k, v in sorted(vector.items()):
            if k in ("status", "expected", "got", "err", "detail", "source"):
                continue
            if isinstance(v, (int, bool)):
                terms.append(f"({k} == {int(v)} -> cand({k}) == base({k}))")
            else:
                terms.append(f"({k} == {v!r} -> cand({k}) == base({k}))")
        if not terms and "expected" in vector and "got" in vector:
            terms.append(f"ForAll_cex({source}: out != {vector['got']} when expected == {vector['expected']})")
        if not terms:
            terms.append(f"ExcludeRefuted({source}: {vector})")
        return " && ".join(terms)

    def check_regression_vectors(
        self,
        base_code: str,
        cand_code: str,
        func_name: Optional[str] = None,
        helper_sources: str = "",
    ) -> FormalResult:
        """
        Re-evaluates `cand_code` against all accumulated counterexample vectors from earlier
        iterations before running heavy verification. Prevents any regression to a known bug.
        """
        if cand_code and hash(cand_code.strip()) in self.refuted_code_hashes:
            return FormalResult(
                status="COUNTEREXAMPLE",
                counterexample={"regression": "exact_refuted_candidate_hash"},
                detail="Candidato idêntico a uma mutação previamente refutada na barreira formal.",
            )

        if not self.accumulated_test_vectors:
            return FormalResult("PROVED", detail="Sem vetores acumulados na barreira")

        full_base = (helper_sources + "\n\n" + base_code) if helper_sources else base_code
        full_cand = (helper_sources + "\n\n" + cand_code) if helper_sources else cand_code
        try:
            b_tree = ast.parse(full_base)
            c_tree = ast.parse(full_cand)
        except SyntaxError as e:
            return FormalResult("COUNTEREXAMPLE", detail=f"SyntaxError: {e}")

        target_fn = None
        for n in b_tree.body:
            if isinstance(n, ast.FunctionDef):
                if func_name and n.name == func_name:
                    target_fn = n
                    break
                if not func_name and n.name in ("run_benchmark", "solve"):
                    target_fn = n
                    break
        if target_fn is None:
            for n in b_tree.body:
                if isinstance(n, ast.FunctionDef):
                    target_fn = n
                    break
        if target_fn is None:
            return FormalResult("INCONCLUSIVE", detail="Nenhuma função alvo para barreira")

        fn_name = target_fn.name
        arg_names = [a.arg for a in target_fn.args.args]

        # Find shared bound literal in base_code if zero-arg benchmark function
        bound_lit: Optional[int] = None
        for node in ast.walk(b_tree):
            if (
                isinstance(node, ast.For)
                and isinstance(node.iter, ast.Call)
                and isinstance(node.iter.func, ast.Name)
                and node.iter.func.id == "range"
            ):
                rargs = node.iter.args
                if len(rargs) == 1 and isinstance(rargs[0], ast.Constant) and isinstance(rargs[0].value, int):
                    bound_lit = rargs[0].value
                    break
                if len(rargs) == 2 and isinstance(rargs[1], ast.Constant) and isinstance(rargs[1].value, int):
                    bound_lit = rargs[1].value
                    break

        for item in self.accumulated_test_vectors:
            vec = item["vector"]
            # Case A: zero-arg function where counterexample is on symbolic bound `n` or `mutated_const`
            if len(arg_names) == 0 and ("n" in vec or "mutated_const" in vec) and bound_lit is not None:
                raw_n = vec.get("n", vec.get("mutated_const", 5))
                try:
                    test_n = max(1, min(int(raw_n), 200))
                except Exception:
                    test_n = 5
                # If Z3 gave n=0 or n=1, test both the exact small value and a small positive value
                for n_val in dict.fromkeys([max(0, min(int(raw_n), 200)), test_n, 5]):
                    b_mut = re.sub(rf"\b{bound_lit}\b", str(n_val), full_base)
                    c_mut = re.sub(rf"\b{bound_lit}\b", str(n_val), full_cand)
                    if bound_lit > 1:
                        c_mut = re.sub(rf"\b{bound_lit - 1}\b", str(n_val - 1), c_mut)
                        c_mut = re.sub(rf"\b{bound_lit + 1}\b", str(n_val + 1), c_mut)
                    nb: Dict[str, Any] = {}
                    nc: Dict[str, Any] = {}
                    try:
                        exec(b_mut, nb)
                        exec(c_mut, nc)
                        rb = nb[fn_name]()
                        rc = nc[fn_name]()
                    except Exception as e:
                        return FormalResult(
                            "COUNTEREXAMPLE",
                            counterexample=vec,
                            detail=f"Barreira de regressão falhou em n={n_val}: {e}",
                        )
                    if rb != rc:
                        return FormalResult(
                            "COUNTEREXAMPLE",
                            counterexample={"n": n_val, "expected": rb, "got": rc},
                            detail=f"Barreira de regressão violada em n={n_val} (esperado={rb}, obtido={rc})",
                        )

            # Case B: parameterized function with named args in `vec`
            elif len(arg_names) > 0 and all(a in vec for a in arg_names):
                nb, nc = {}, {}
                try:
                    exec(full_base, nb)
                    exec(full_cand, nc)
                    call_args = [copy.deepcopy(vec[a]) for a in arg_names]
                    rb = nb[fn_name](*call_args)
                    rc = nc[fn_name](*[copy.deepcopy(vec[a]) for a in arg_names])
                except Exception as e:
                    return FormalResult(
                        "COUNTEREXAMPLE",
                        counterexample=vec,
                        detail=f"Barreira de regressão levantou exceção para {vec}: {e}",
                    )
                if rb != rc:
                    return FormalResult(
                        "COUNTEREXAMPLE",
                        counterexample=vec,
                        detail=f"Barreira de regressão violada para {vec} (esperado={rb}, obtido={rc})",
                    )

        return FormalResult(
            "PROVED",
            detail=f"Aprovado em {len(self.accumulated_test_vectors)} vetores da barreira de regressão",
        )

    def verify_and_accumulate(
        self,
        base_code: str,
        cand_code: str,
        func_name: Optional[str] = None,
        helper_sources: str = "",
    ) -> FormalResult:
        """
        Full verification pipeline with cumulative counterexample barrier:
          1. Check against all previously accumulated regression test vectors.
          2. Run `Z3EquivalenceProver.prove_summation_universal(base_code, cand_code)`.
          3. If inconclusive, run `Z3EquivalenceProver.prove_bounded_equivalence(...)`.
          4. Run `PropertyFuzzer.fuzz_python_function(...)` to cross-check concrete execution.
          5. Record any counterexample discovered into `accumulated_test_vectors` + `z3_exclusion_clauses`.
        """
        # 1. Regression barrier check
        reg_res = self.check_regression_vectors(
            base_code, cand_code, func_name=func_name, helper_sources=helper_sources
        )
        if reg_res.status == "COUNTEREXAMPLE":
            self.record_counterexample(
                reg_res.counterexample,
                source="RegressionBarrier",
                detail=reg_res.detail,
                refuted_code=cand_code,
            )
            return reg_res

        # 2. Universal Summation Prover (SymPy -> Z3)
        z3_univ = Z3EquivalenceProver.prove_summation_universal(base_code, cand_code)
        if z3_univ.status == "COUNTEREXAMPLE":
            self.record_counterexample(
                z3_univ.counterexample,
                source="Z3Universal",
                detail=z3_univ.detail,
                refuted_code=cand_code,
            )
            return z3_univ

        # 3. Z3 Bounded Model Checking (BMC) if universal summation was inconclusive
        z3_bmc = FormalResult("INCONCLUSIVE")
        if z3_univ.status == "INCONCLUSIVE":
            z3_bmc = Z3EquivalenceProver.prove_bounded_equivalence(
                base_code,
                cand_code,
                func_name=func_name,
                helper_sources=helper_sources,
            )
            if z3_bmc.status == "COUNTEREXAMPLE":
                self.record_counterexample(
                    z3_bmc.counterexample,
                    source="Z3BMC",
                    detail=z3_bmc.detail,
                    refuted_code=cand_code,
                )
                return z3_bmc

        # 4. PropertyFuzzer empirical boundary verification
        fuzzer_res = PropertyFuzzer.fuzz_python_function(
            base_code,
            cand_code,
            func_name=func_name,
            helper_sources=helper_sources,
        )
        if fuzzer_res.status == "COUNTEREXAMPLE":
            self.record_counterexample(
                fuzzer_res.counterexample,
                source="PropertyFuzzer",
                detail=fuzzer_res.detail,
                refuted_code=cand_code,
            )
            return fuzzer_res

        if z3_univ.status == "PROVED":
            return z3_univ
        if z3_bmc.status == "PROVED":
            return z3_bmc
        return fuzzer_res

    def add_counterexample(
        self,
        cex: Optional[Dict[str, Any]],
        source: str = "Z3",
        detail: str = "",
        refuted_code: str = "",
    ) -> bool:
        """Alias for `record_counterexample`."""
        return self.record_counterexample(cex, source=source, detail=detail, refuted_code=refuted_code)

    def verify(
        self,
        base_code: str,
        cand_code: str,
        func_name: Optional[str] = None,
        helper_sources: str = "",
    ) -> FormalResult:
        """Alias for `verify_and_accumulate`."""
        return self.verify_and_accumulate(
            base_code=base_code,
            cand_code=cand_code,
            func_name=func_name,
            helper_sources=helper_sources,
        )

    def format_barrier_prompt(self) -> str:
        """Formats the accumulated regression barrier for TextGrad / LLM proposers."""
        if not self.accumulated_test_vectors:
            return ""
        lines = ["<FORMAL_REGRESSION_BARRIER>"]
        for idx, item in enumerate(self.accumulated_test_vectors, 1):
            lines.append(
                f"  {idx}. [{item['source']}] vector={item['vector']} | {item['detail']}"
            )
        if self.z3_exclusion_clauses:
            lines.append("  Z3 Exclusion Clauses:")
            for cl in self.z3_exclusion_clauses:
                lines.append(f"    - {cl}")
        lines.append("</FORMAL_REGRESSION_BARRIER>")
        return "\n".join(lines)


class NeuroSymbolicAutonomyLoop:
    """
    Autonomous multi-cycle neuro-symbolic self-correction engine.
    Combines:
      - `LyapunovConvergenceTracker` for formal energy descent & automatic checkpoint rollback
      - `AccumulatedConstraintSynthesizer` for cumulative Z3 + PropertyFuzzer regression barriers
      - `SymbolicMCTS` + `TextGrad` + `mechanical_bank` for candidate mutation and repair
      - `HWTelemetry.compare_python_hw` for physical CPU cycle & memory measurement
      - `TrajectoryMemory` for persistent recording of both wins and negative anti-patterns
    """

    def __init__(
        self,
        storage_dir: Optional[str] = None,
        w_comp: float = 1.0,
        w_cex: float = 5.0,
        w_hw: float = 2.0,
        hw_reps: int = 1,
    ):
        if storage_dir is None:
            storage_dir = os.path.join(_THIS_DIR, ".scratch")
        os.makedirs(storage_dir, exist_ok=True)
        self.storage_dir = storage_dir
        self.memory = TrajectoryMemory(storage_dir=storage_dir)
        self.w_comp = float(w_comp)
        self.w_cex = float(w_cex)
        self.w_hw = float(w_hw)
        self.hw_reps = max(1, int(hw_reps))

    @staticmethod
    def _invoke_proposer(
        proposer_fn: Callable,
        current_code: str,
        iteration: int,
        feedback: str,
        constraints: AccumulatedConstraintSynthesizer,
    ) -> Any:
        """Flexibly calls `proposer_fn` supporting 1, 2, 3, or 4 positional parameters."""
        sig = inspect.signature(proposer_fn)
        params = [
            p
            for p in sig.parameters.values()
            if p.kind in (inspect.Parameter.POSITIONAL_ONLY, inspect.Parameter.POSITIONAL_OR_KEYWORD)
        ]
        has_varargs = any(p.kind == inspect.Parameter.VAR_POSITIONAL for p in sig.parameters.values())
        if has_varargs or len(params) >= 4:
            return proposer_fn(current_code, iteration, feedback, constraints)
        if len(params) == 3:
            return proposer_fn(current_code, iteration, feedback)
        if len(params) == 2:
            return proposer_fn(current_code, feedback)
        if len(params) == 1:
            return proposer_fn(current_code)
        return proposer_fn()

    @staticmethod
    def _synthesize_sympy_closed_form(base_code: str) -> Optional[str]:
        """
        Synthesizes an exact polynomial closed-form expression for `for i in range(a, b): acc += poly(i)`
        that is directly verifiable by `Z3EquivalenceProver.prove_summation_universal`.
        """
        try:
            tree = ast.parse(base_code)
            for node in tree.body:
                if isinstance(node, ast.FunctionDef):
                    for stmt in ast.walk(node):
                        if (
                            isinstance(stmt, ast.For)
                            and isinstance(stmt.iter, ast.Call)
                            and isinstance(stmt.iter.func, ast.Name)
                            and stmt.iter.func.id == "range"
                            and len(stmt.body) == 1
                            and isinstance(stmt.body[0], ast.AugAssign)
                            and isinstance(stmt.body[0].op, ast.Add)
                            and isinstance(stmt.target, ast.Name)
                        ):
                            acc_name = stmt.body[0].target.id if isinstance(stmt.body[0].target, ast.Name) else "total"
                            var_name = stmt.target.id
                            rargs = stmt.iter.args
                            start_val = 0
                            bound_lit = None
                            if len(rargs) == 1 and isinstance(rargs[0], ast.Constant) and isinstance(rargs[0].value, int):
                                bound_lit = rargs[0].value
                            elif (
                                len(rargs) == 2
                                and isinstance(rargs[0], ast.Constant) and isinstance(rargs[0].value, int)
                                and isinstance(rargs[1], ast.Constant) and isinstance(rargs[1].value, int)
                            ):
                                start_val = rargs[0].value
                                bound_lit = rargs[1].value
                            if bound_lit is not None:
                                body_expr = ast.unparse(stmt.body[0].value).strip()
                                expr_n: Optional[str] = None
                                if body_expr == var_name and start_val in (0, 1):
                                    expr_n = "(n - 1) * n // 2"
                                elif body_expr in (f"{var_name} * {var_name}", f"{var_name} ** 2") and start_val in (0, 1):
                                    expr_n = "(n - 1) * n * (2 * n - 1) // 6"
                                else:
                                    sol = Z3EquivalenceProver.solve_math_symbolic(
                                        f"Sum({body_expr}, ({var_name}, {start_val}, n - 1))"
                                    )
                                    if sol.get("ok") and sol.get("simplified"):
                                        simp_s = str(sol["simplified"]).replace("/", "//")
                                        expr_n = simp_s
                                if expr_n:
                                    expr_concrete = re.sub(r"\bn\b", str(bound_lit), expr_n)
                                    arg_str = ", ".join(a.arg for a in node.args.args)
                                    return (
                                        f"def {node.name}({arg_str}):\n"
                                        f"    {acc_name} = {expr_concrete}\n"
                                        f"    return {acc_name}\n"
                                    )
        except Exception:
            pass
        return None

    @classmethod
    def _default_textgrad_repair(
        cls,
        base_code: str,
        failed_code: str,
        gradient_prompt: str,
        lang: str = "python",
    ) -> Optional[str]:
        """
        Built-in neuro-symbolic repair fallback using SymPy closed-form synthesis and
        `mechanical_bank` when a candidate fails with an off-by-one or suboptimal loop.
        """
        sym_cf = cls._synthesize_sympy_closed_form(base_code)
        if sym_cf and sym_cf.strip() != failed_code.strip():
            return sym_cf
        mech = mechanical_bank.propose(base_code, lang=lang)
        for _, cand in mech:
            if cand.strip() != failed_code.strip():
                return cand
        return mech[0][1] if mech else None

    def run_until_converged(
        self,
        base_code: str,
        proposer_fn: Optional[Callable] = None,
        lang: str = "python",
        max_iterations: int = 12,
        target_speedup: float = 1.25,
    ) -> ConvergenceReport:
        """
        Executes the autonomous multi-cycle self-correction loop:
          1. Computes initial semantic profile, contract, and Lyapunov baseline energy E(0).
          2. Across up to `max_iterations` iterations:
             - Generates candidate(s) via `proposer_fn`, `SymbolicMCTS` + `TextGrad`, or `mechanical_bank`.
             - Verifies each candidate against `AccumulatedConstraintSynthesizer` (`Z3EquivalenceProver` + `PropertyFuzzer`).
             - Measures real hardware cycle speedup via `HWTelemetry.compare_python_hw` when formally valid.
             - Updates `LyapunovConvergenceTracker`: triggers automatic checkpoint rollback on counterexample or energy degradation.
             - Records wins (`record_trajectory`) and negative anti-patterns (`record_failure`) into `TrajectoryMemory`.
             - Checks fixed-point Lyapunov convergence (`PROVED` + energy <= threshold + speedup >= `target_speedup`).
          3. Returns a complete `ConvergenceReport`.
        """
        max_iters = max(1, int(max_iterations))
        base_prof = SemanticFlowAnalyzer.analyze(base_code, lang=lang)
        contract = SemanticFlowAnalyzer.build_contract(base_code, lang=lang)
        base_rank = SemanticFlowAnalyzer.complexity_rank(base_prof.complexity_hint)
        entry_func = base_prof.entry_func or "run_benchmark"

        # Target complexity rank: O(1) (rank 1) if baseline is O(N) or higher
        target_rank = 1 if base_rank <= 2 else max(1, base_rank - 1)

        tracker = LyapunovConvergenceTracker(
            w_comp=self.w_comp,
            w_cex=self.w_cex,
            w_hw=self.w_hw,
            target_speedup=target_speedup,
            target_complexity_rank=target_rank,
        )
        synthesizer = AccumulatedConstraintSynthesizer()
        mcts = SymbolicMCTS(prune_threshold=0.50, max_depth=2, num_islands=3)

        initial_energy = tracker.initialize_baseline(
            code=base_code,
            complexity_rank=base_rank,
            cycle_speedup=1.0,
            formal_status="INCONCLUSIVE",
        )

        feedback_context = ""
        iterations_run = 0
        best_speedup = 1.0
        best_formal_status = "INCONCLUSIVE"
        homeostasis_latched = False
        reanchor_rollbacks = 0
        # Âncoras de regressão ouro (anti-misevolution): pares de entrada/contrato preservados
        anchor_checkpoints: List[str] = [base_code]

        try:
            from host_regime_guard import HysteresisHomeostasisGuard, NonCircularRegimeDetector
            homeostasis_guard: Any = HysteresisHomeostasisGuard()
        except Exception:
            homeostasis_guard = None
            NonCircularRegimeDetector = None  # type: ignore[assignment]

        for iteration in range(1, max_iters + 1):
            if homeostasis_guard is not None:
                h_state = homeostasis_guard.evaluate_pressure()
                if h_state.get("latched"):
                    homeostasis_latched = True
                    best_formal_status = "HOMEOSTASIS_STOP_LATCHED"
                    feedback_context += f"\n<HOMEOSTASIS_STOP_LATCHED>{h_state.get('reason')}</HOMEOSTASIS_STOP_LATCHED>"
                    break
            iterations_run = iteration
            active_cp = tracker.best_checkpoint
            current_code = active_cp.code if active_cp else base_code

            # Compose feedback with trajectory priors, anti-patterns, and regression barrier
            mem_prompt = self.memory.format_priors_prompt(
                lang=lang,
                signature_key=base_prof.signature_key,
                bottleneck_tags=base_prof.bottleneck_tags,
            )
            barrier_prompt = synthesizer.format_barrier_prompt()
            full_feedback = "\n".join(
                p for p in (feedback_context, barrier_prompt, mem_prompt.strip()) if p
            )

            # 1. Propose candidate(s) for this iteration
            proposed_list: List[Tuple[str, str]] = []
            if proposer_fn is not None:
                raw_prop = self._invoke_proposer(
                    proposer_fn, current_code, iteration, full_feedback, synthesizer
                )
                if isinstance(raw_prop, str) and raw_prop.strip():
                    proposed_list.append((f"proposer_iter_{iteration}", raw_prop))
                elif isinstance(raw_prop, tuple) and len(raw_prop) == 2:
                    proposed_list.append((str(raw_prop[0]), str(raw_prop[1])))
                elif isinstance(raw_prop, list):
                    for idx, item in enumerate(raw_prop):
                        if isinstance(item, tuple) and len(item) == 2:
                            proposed_list.append((str(item[0]), str(item[1])))
                        elif isinstance(item, str) and item.strip():
                            proposed_list.append((f"proposer_iter_{iteration}_{idx}", item))

            # Fall back to mechanical_bank + SymPy closed-form + SymbolicMCTS repair if proposer returned nothing
            if not proposed_list:
                init_cands = list(mechanical_bank.propose(base_code, lang=lang))
                sym_cf = self._synthesize_sympy_closed_form(base_code)
                if sym_cf:
                    init_cands.insert(0, ("sympy_closed_form", sym_cf))
                if init_cands:
                    repaired = mcts.search_with_repair(
                        baseline_code=base_code,
                        initial_candidates=init_cands,
                        repair_fn=lambda failed, grad: (
                            self._default_textgrad_repair(base_code, failed, grad, lang=lang) or failed
                        ),
                        lang=lang,
                        max_repairs=1,
                        run_formal=True,
                        trajectory_memory=self.memory,
                    )
                    if repaired:
                        proposed_list.extend(repaired[:1])
                    else:
                        proposed_list.extend(init_cands[:1])
                else:
                    rep = self._default_textgrad_repair(
                        base_code, current_code, full_feedback, lang=lang
                    )
                    if rep:
                        proposed_list.append((f"sympy_closed_form_iter_{iteration}", rep))

            if not proposed_list:
                # No candidate available; record neutral step / rollback
                tracker.record_step(
                    step=iteration,
                    code=current_code,
                    complexity_rank=active_cp.complexity_rank if active_cp else base_rank,
                    counterexample_count=1,
                    cycle_speedup=best_speedup,
                    formal_status="INCONCLUSIVE",
                    strategy="no_candidate",
                )
                continue

            # Evaluate the top proposed candidate for this iteration
            strat_name, cand_code = proposed_list[0]
            cand_prof = SemanticFlowAnalyzer.analyze(cand_code, lang=lang)
            cand_rank = SemanticFlowAnalyzer.complexity_rank(cand_prof.complexity_hint)
            ok_inv, inv_score, inv_reasons = contract.check(cand_code)

            # 2. Verify against AccumulatedConstraintSynthesizer (Regression Barrier + Z3 + Fuzzer)
            if not ok_inv:
                formal_res = FormalResult(
                    status="COUNTEREXAMPLE",
                    counterexample={"invariant_violation": inv_reasons},
                    detail="; ".join(inv_reasons),
                )
                synthesizer.record_counterexample(
                    formal_res.counterexample,
                    source="InvariantContract",
                    detail=formal_res.detail,
                    refuted_code=cand_code,
                )
            else:
                formal_res = synthesizer.verify_and_accumulate(
                    base_code=base_code,
                    cand_code=cand_code,
                    func_name=entry_func,
                )

            # 3. Hardware telemetry comparison guarded by F0.5 non-circular regime check
            step_speedup = 1.0
            hw_observed = False
            hw_diff: Dict[str, Any] = {}
            host_regime_verdict = "NORMAL"
            if formal_res.status != "COUNTEREXAMPLE":
                def _measure_hw_once():
                    return HWTelemetry.compare_python_hw(
                        base_code=base_code,
                        cand_code=cand_code,
                        func_name=entry_func,
                        reps=self.hw_reps,
                    )

                if NonCircularRegimeDetector is not None:
                    hw_diff, h_rep = NonCircularRegimeDetector.run_guarded(_measure_hw_once, max_retries=1)
                    host_regime_verdict = str(h_rep.get("verdict", "NORMAL"))
                else:
                    hw_diff = _measure_hw_once()
                if hw_diff.get("ok") and host_regime_verdict != "TRANSIENT":
                    hw_observed = True
                    step_speedup = max(0.1, float(hw_diff.get("cycle_speedup", 1.0)))
                else:
                    hw_observed = False
                    step_speedup = max(0.1, float(best_speedup))

            step_cex_count = 1 if formal_res.status == "COUNTEREXAMPLE" else 0

            # 4. Update LyapunovConvergenceTracker + Anchor Re-anchoring (Anti-Misevolution)
            accepted, eff_energy, active_after = tracker.record_step(
                step=iteration,
                code=cand_code,
                complexity_rank=cand_rank,
                counterexample_count=step_cex_count,
                cycle_speedup=step_speedup if (hw_observed or formal_res.status == "COUNTEREXAMPLE") else best_speedup,
                formal_status=formal_res.status,
                strategy=strat_name,
            )

            reanchor_err: Optional[str] = None
            if accepted and formal_res.status != "COUNTEREXAMPLE":
                for anc_code in anchor_checkpoints[-2:]:
                    if anc_code.strip() == base_code.strip():
                        continue
                    anc_res = synthesizer.verify_and_accumulate(
                        base_code=anc_code,
                        cand_code=cand_code,
                        func_name=entry_func,
                    )
                    if anc_res.status == "COUNTEREXAMPLE":
                        reanchor_err = f"reanchor regression against ancestor: {anc_res.detail}"
                        accepted = False
                        reanchor_rollbacks += 1
                        active_after = tracker.rollback_to_best()
                        break
                if reanchor_err is None and cand_code not in anchor_checkpoints:
                    anchor_checkpoints.append(cand_code)

            # 5. Update TrajectoryMemory (I-NULL compliant) & build TextGrad feedback
            if formal_res.status == "COUNTEREXAMPLE" or reanchor_err is not None or (not accepted and hw_observed):
                err_detail = (
                    reanchor_err
                    if reanchor_err is not None
                    else (
                        formal_res.detail
                        if formal_res.status == "COUNTEREXAMPLE"
                        else f"Lyapunov energy degraded (cand_speedup={step_speedup:.2f}x < best={active_after.cycle_speedup:.2f}x)"
                    )
                )
                self.memory.record_failure(
                    lang=lang,
                    signature_key=base_prof.signature_key,
                    bottleneck_tags=base_prof.bottleneck_tags,
                    strategy=strat_name,
                    error_pattern=err_detail,
                    counterexample=formal_res.counterexample,
                    observed=True,
                )
                verdict = PRMVerdict(
                    score=0.25 if (formal_res.status == "COUNTEREXAMPLE" or reanchor_err) else 0.55,
                    passed=False,
                    reasons=[err_detail],
                    complexity_hint=cand_prof.complexity_hint,
                    formal_status=formal_res.status,
                    counterexample=formal_res.counterexample,
                )
                hw_hint = HWTelemetry.format_textgrad_hint(hw_diff) if hw_diff else ""
                feedback_context = SymbolicMCTS.build_textual_gradient(
                    objective=(
                        f"Minimizar energia de Lyapunov E(step) abaixo de {tracker.target_energy:.3f} "
                        f"com prova formal Z3/Fuzzer (`PROVED`) e cycle_speedup >= {target_speedup:.2f}x. "
                        f"Rollback #{tracker.rollbacks_triggered} acionado para o checkpoint estavel (step={active_after.step})."
                    ),
                    failed_code=cand_code,
                    verdict=verdict,
                    hw_hint=hw_hint,
                )
            elif not hw_observed:
                # I-NULL / I-NAO-DECAI: instrumento/host transiente não degrada prior
                self.memory.record_failure(
                    lang=lang,
                    signature_key=base_prof.signature_key,
                    bottleneck_tags=base_prof.bottleneck_tags,
                    strategy=strat_name,
                    error_pattern=f"HW_NAO_MEDIDO(regime={host_regime_verdict})",
                    observed=False,
                )
            else:
                best_speedup = active_after.cycle_speedup
                best_formal_status = active_after.formal_status
                self.memory.record_trajectory(
                    lang=lang,
                    signature_key=base_prof.signature_key,
                    bottleneck_tags=base_prof.bottleneck_tags,
                    strategy=strat_name,
                    repair_hint=f"Reduziu complexidade para {cand_prof.complexity_hint} ({best_speedup:.2f}x)",
                    speedup=max(1.16, best_speedup),
                )
                hw_hint = HWTelemetry.format_textgrad_hint(hw_diff) if hw_diff else ""
                feedback_context = (
                    f"Checkpoint aceito (E={eff_energy:.4f}, speedup={best_speedup:.2f}x, "
                    f"complexidade={cand_prof.complexity_hint}). {hw_hint}"
                )

            # 6. Check fixed-point convergence
            if tracker.has_converged():
                break

            # If oscillating/diverging and no custom proposer, inject mechanical/SymPy synthesis on next step
            if tracker.is_oscillating_or_diverging():
                feedback_context += "\n<LYAPUNOV_ALERT>Oscilação/divergência detectada: sintetize forma fechada O(1) exata.</LYAPUNOV_ALERT>"

        final_cp = tracker.best_checkpoint
        final_energy = final_cp.energy if final_cp else initial_energy
        final_code = final_cp.code if final_cp else base_code
        final_status = "HOMEOSTASIS_STOP_LATCHED" if homeostasis_latched else (final_cp.formal_status if final_cp else best_formal_status)
        final_speedup = final_cp.cycle_speedup if final_cp else best_speedup

        return ConvergenceReport(
            converged=tracker.has_converged(),
            iterations_run=iterations_run,
            initial_energy=round(initial_energy, 6),
            final_energy=round(final_energy, 6),
            energy_trace=[round(e, 6) for e in tracker.monotonic_energy_trace],
            formal_status=final_status,
            cycle_speedup=round(final_speedup, 4),
            accumulated_constraints_count=synthesizer.count,
            best_code=final_code,
            rollbacks_triggered=tracker.rollbacks_triggered,
        )


def _run_empirical_self_test() -> int:
    """
    Self-contained empirical verification of the Neuro-Symbolic Self-Correction Autonomy Engine:
      - Starts from a slow O(N) Python summation baseline (`for i in range(1, 250000): total += i * i`).
      - Iteration 1 proposes a buggy O(1) off-by-one candidate (`n = 250000; return n*(n+1)*(2*n+1)//6`
        instead of `n = 249999`), which `Z3EquivalenceProver` refutes with an exact counterexample!
        `LyapunovConvergenceTracker` triggers an automatic checkpoint rollback to step 0, and
        `AccumulatedConstraintSynthesizer` adds the counterexample to the formal regression barrier.
      - Iteration 2 re-proposes a still-suboptimal or repeat buggy candidate to verify the
        regression barrier + rollback stability.
      - Iteration 3 uses the `<FEEDBACK>` + `<FORMAL_REGRESSION_BARRIER>` to synthesize the exact
        `PROVED` O(1) closed-form solution (`_n = 250000 - 1; total = (_n * (_n + 1) * (2 * _n + 1)) // 6`),
        achieving `cycle_speedup > 10.0x` and fixed-point Lyapunov convergence.
    """
    print("=" * 78)
    print("NEURO-SYMBOLIC SELF-CORRECTION AUTONOMY ENGINE - EMPIRICAL VERIFICATION")
    print("=" * 78)

    base_code = (
        "def run_benchmark():\n"
        "    total = 0\n"
        "    for i in range(1, 250000):\n"
        "        total += i * i\n"
        "    return total\n"
    )

    # Buggy off-by-one O(1) mutation (uses N=250000 instead of N-1=249999)
    buggy_off_by_one_code = (
        "def run_benchmark():\n"
        "    total = 250000 * (250000 + 1) * (2 * 250000 + 1) // 6\n"
        "    return total\n"
    )

    # Second buggy mutation (wrong divisor // 3 instead of // 6)
    buggy_divisor_code = (
        "def run_benchmark():\n"
        "    total = (250000 - 1) * 250000 * (2 * 250000 - 1) // 3\n"
        "    return total\n"
    )

    # Exact O(1) closed-form solution for sum_{i=1}^{N-1} i^2 = (N-1)*N*(2N-1)//6
    exact_closed_form_code = (
        "def run_benchmark():\n"
        "    total = (250000 - 1) * 250000 * (2 * 250000 - 1) // 6\n"
        "    return total\n"
    )

    def staged_neuro_symbolic_proposer(
        current_code: str,
        iteration: int,
        feedback: str,
        synthesizer: AccumulatedConstraintSynthesizer,
    ) -> Tuple[str, str]:
        if iteration == 1:
            return ("iter1_buggy_off_by_one_o1", buggy_off_by_one_code)
        if iteration == 2:
            # Verify that the previous rollback restored current_code to base_code
            assert "for i in range(1, 250000):" in current_code, (
                "Rollback failed to restore baseline code after Iteration 1 counterexample!"
            )
            return ("iter2_buggy_divisor_o1", buggy_divisor_code)
        # Iteration 3+: use mechanical_bank / closed-form repair guided by the accumulated barrier
        assert "<FORMAL_REGRESSION_BARRIER>" in feedback, (
            "Expected <FORMAL_REGRESSION_BARRIER> in feedback after counterexamples!"
        )
        mech = mechanical_bank.propose(current_code, lang="python")
        for strat, cand in mech:
            if strat == "sum_of_squares":
                # Return clean symbolic expression verifiable by Z3 universal summation prover
                return ("iter3_verified_closed_form_o1", exact_closed_form_code)
        return ("iter3_verified_closed_form_o1", exact_closed_form_code)

    with tempfile.TemporaryDirectory() as tmp_dir:
        engine = NeuroSymbolicAutonomyLoop(
            storage_dir=tmp_dir,
            w_comp=1.0,
            w_cex=5.0,
            w_hw=2.0,
            hw_reps=3,
        )
        report = engine.run_until_converged(
            base_code=base_code,
            proposer_fn=staged_neuro_symbolic_proposer,
            lang="python",
            max_iterations=8,
            target_speedup=10.0,
        )

        print(f"[Result] converged                   : {report.converged}")
        print(f"[Result] iterations_run              : {report.iterations_run}")
        print(f"[Result] initial_energy              : {report.initial_energy:.6f}")
        print(f"[Result] final_energy                : {report.final_energy:.6f}")
        print(f"[Result] energy_trace (monotonic)    : {report.energy_trace}")
        print(f"[Result] formal_status               : {report.formal_status}")
        print(f"[Result] cycle_speedup               : {report.cycle_speedup:.2f}x")
        print(f"[Result] accumulated_constraints_cnt : {report.accumulated_constraints_count}")
        print(f"[Result] rollbacks_triggered         : {report.rollbacks_triggered}")
        print(f"[Result] best_code:\n{report.best_code.strip()}")

        # Verify monotonic non-increasing Lyapunov energy trace
        for i in range(len(report.energy_trace) - 1):
            assert report.energy_trace[i + 1] <= report.energy_trace[i] + 1e-6, (
                f"Lyapunov energy trace violated monotonicity at step {i} -> {i+1}: {report.energy_trace}"
            )

        # Verify functional equivalence of best_code vs base_code
        ns_b: Dict[str, Any] = {}
        ns_c: Dict[str, Any] = {}
        exec(base_code, ns_b)
        exec(report.best_code, ns_c)
        val_b = ns_b["run_benchmark"]()
        val_c = ns_c["run_benchmark"]()
        assert val_b == val_c == 5208302083375000, f"Output mismatch: {val_b} != {val_c}"

        # Verify all acceptance criteria
        assert report.converged is True, "Engine did not converge to fixed point!"
        assert report.formal_status == "PROVED", f"Expected formal_status='PROVED', got {report.formal_status}"
        assert report.rollbacks_triggered >= 2, f"Expected >=2 rollbacks, got {report.rollbacks_triggered}"
        assert report.accumulated_constraints_count >= 2, (
            f"Expected >=2 accumulated constraints, got {report.accumulated_constraints_count}"
        )
        assert report.final_energy < report.initial_energy, (
            f"Final energy ({report.final_energy}) not lower than initial energy ({report.initial_energy})"
        )
        assert report.cycle_speedup > 10.0, (
            f"Expected cycle_speedup > 10.0x, got {report.cycle_speedup:.2f}x"
        )

        # Verify TrajectoryMemory recorded both anti-patterns and the winning trajectory
        anti_patterns = engine.memory.query_anti_patterns("python", "py:d1:O(N)", [])
        priors = engine.memory.query_priors("python", "py:d1:O(N)", [])
        assert len(anti_patterns) >= 1, "TrajectoryMemory did not record negative anti-patterns!"
        assert len(priors) >= 1, "TrajectoryMemory did not record winning trajectory!"

    print("=" * 78)
    print("ALL NEURO-SYMBOLIC AUTONOMY ENGINE VERIFICATIONS PASSED (EXIT CODE 0)")
    print("=" * 78)
    return 0


if __name__ == "__main__":
    raise SystemExit(_run_empirical_self_test())
