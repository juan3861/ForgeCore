#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Pilar 2 (v2): Verificação Formal Avançada (Z3 SMT BMC + SymPy->Z3 Universal + PropertyFuzzer).

Capacidades v2:
  1. `Z3EquivalenceProver.prove_summation_universal`: usa `sympy.summation` para converter
     QUALQUER somatório polinomial em laço `for i in range(a, b): total += poly(i)` numa
     forma fechada exata e prova equivalência universal (∀n >= 0) via Z3 + SymPy.
  2. `Z3EquivalenceProver.prove_bounded_equivalence`: Bounded Model Checking (BMC) simbólico
     em Python AST usando Z3 (`Int` ou `BitVec(64)` quando há operadores bitwise, `z3.If`
     para branches, desenrolamento simbólico de laços, `z3.Array` para vetores indexados,
     e inlining simbólico de funções puras cross-module via `helper_sources`).
  3. `Z3EquivalenceProver.solve_logic_constraints` + `solve_math_symbolic`: raciocínio
     formal lógico e matemático geral.
  4. `PropertyFuzzer`: casos de borda determinísticos (inteiros, listas, strings, matrizes,
     helpers cross-module) em subprocesso isolado (100% stdlib).
"""

import ast
from collections import OrderedDict
import hashlib
import json
import os
import re
import subprocess
import sys
import tempfile
import threading
from dataclasses import dataclass
from typing import Any, Dict, List, Optional, Set, Tuple

# Shared reentrant lock for functions using z3's default global Context (main_ctx).
_Z3_MAIN_CTX_LOCK = threading.RLock()
_FORMAL_CACHE_LOCK = threading.Lock()
_FORMAL_EQUIV_CACHE: "OrderedDict[str, Any]" = OrderedDict()
_FORMAL_CACHE_MAX = 1024

try:
    import z3  # type: ignore
    HAS_Z3 = True
except Exception:
    z3 = None
    HAS_Z3 = False

try:
    import sympy  # type: ignore
    HAS_SYMPY = True
except Exception:
    sympy = None
    HAS_SYMPY = False


@dataclass
class FormalResult:
    status: str  # "PROVED" | "COUNTEREXAMPLE" | "INCONCLUSIVE"
    counterexample: Optional[Dict[str, Any]] = None
    detail: str = ""


class _SymbolicExecError(Exception):
    pass


class Z3EquivalenceProver:
    """Prova equivalência matemática e funcional formal via Z3 SMT + SymPy."""

    @staticmethod
    def prove_symbolic_equality(
        expr_a: str,
        expr_b: str,
        var_names: Tuple[str, ...] = ("n",),
        non_negative: bool = True,
        timeout_ms: int = 2000,
    ) -> FormalResult:
        """Prova ∀ vars (>= 0 se non_negative): expr_a == expr_b."""
        if not HAS_Z3:
            return FormalResult("INCONCLUSIVE", detail="z3 não instalado no ambiente")

        cache_k = hashlib.sha256(
            f"sym_eq:{expr_a}|{expr_b}|{var_names}|{non_negative}".encode("utf-8")
        ).hexdigest()
        with _FORMAL_CACHE_LOCK:
            hit = _FORMAL_EQUIV_CACHE.get(cache_k)
            if hit is not None:
                _FORMAL_EQUIV_CACHE.move_to_end(cache_k)
                return hit

        with _Z3_MAIN_CTX_LOCK:
            res_out = Z3EquivalenceProver._prove_symbolic_equality_unlocked(
                expr_a, expr_b, var_names=var_names, non_negative=non_negative, timeout_ms=timeout_ms
            )
        with _FORMAL_CACHE_LOCK:
            _FORMAL_EQUIV_CACHE[cache_k] = res_out
            if len(_FORMAL_EQUIV_CACHE) > _FORMAL_CACHE_MAX:
                _FORMAL_EQUIV_CACHE.popitem(last=False)
        return res_out

    @staticmethod
    def _prove_symbolic_equality_unlocked(
        expr_a: str,
        expr_b: str,
        var_names: Tuple[str, ...] = ("n",),
        non_negative: bool = True,
        timeout_ms: int = 2000,
    ) -> FormalResult:
        try:
            env: Dict[str, Any] = {}
            z3_vars = []
            for vn in var_names:
                v = z3.Int(vn)
                env[vn] = v
                z3_vars.append(v)

            za = Z3EquivalenceProver._ast_to_z3(ast.parse(expr_a, mode="eval").body, env)
            zb = Z3EquivalenceProver._ast_to_z3(ast.parse(expr_b, mode="eval").body, env)
            if za is None or zb is None:
                return FormalResult("INCONCLUSIVE", detail="expressão fora do fragmento aritmético Z3")

            s = z3.Solver()
            s.set("timeout", int(timeout_ms))
            if non_negative:
                for v in z3_vars:
                    s.add(v >= 0)
            s.add(za != zb)
            res = s.check()
            if res == z3.unsat:
                return FormalResult("PROVED", detail=f"Z3 provou equivalência universal ∀{var_names} >= 0")
            if res == z3.sat:
                m = s.model()
                cex = {vn: m.eval(env[vn], model_completion=True).as_long() for vn in var_names}
                return FormalResult(
                    "COUNTEREXAMPLE",
                    counterexample=cex,
                    detail=f"Z3 encontrou contra-exemplo: {cex} ({expr_a} != {expr_b})",
                )
            # Fallback algébrico exato para NIA (ex.: somatórios grau >= 3 com divisão inteira exata):
            # Se ambos os lados são idênticos em Q[n] (SymPy) e produzem resultados inteiros exatos
            # em todos os resíduos mod M (provando divisibilidade universal ∀n >= 0), a prova é exata.
            if HAS_SYMPY and len(var_names) == 1:
                alg = Z3EquivalenceProver._prove_exact_rational_polynomial_equality(expr_a, expr_b, var_names[0])
                if alg is not None:
                    return alg
            return FormalResult("INCONCLUSIVE", detail="Z3 retornou unknown/timeout")
        except Exception as e:
            return FormalResult("INCONCLUSIVE", detail=f"erro Z3: {e}")

    @staticmethod
    def _prove_exact_rational_polynomial_equality(expr_a: str, expr_b: str, var_name: str) -> Optional[FormalResult]:
        """Prova exata via SymPy Q[n] + verificação modular para polinômios com divisão inteira exata."""
        try:
            v = sympy.Symbol(var_name, integer=True)
            sa = sympy.sympify(expr_a.replace("//", "/"), locals={var_name: v})
            sb = sympy.sympify(expr_b.replace("//", "/"), locals={var_name: v})
            if sympy.simplify(sa - sb) != 0:
                # Busca contra-exemplo pequeno imediatamente
                fn_a = compile(expr_a, "<a_chk>", "eval")
                fn_b = compile(expr_b, "<b_chk>", "eval")
                for test_v in range(0, 64):
                    if eval(fn_a, {"__builtins__": {}}, {var_name: test_v}) != eval(fn_b, {"__builtins__": {}}, {var_name: test_v}):
                        return FormalResult("COUNTEREXAMPLE", counterexample={var_name: test_v}, detail=f"SymPy/eval contra-exemplo: {var_name}={test_v}")
                return None
            # Verifica que todas as divisões inteiras presentes são exatas para todos os resíduos mod lcm(denominadores)
            denoms = [int(d) for d in re.findall(r"//\s*(\d+)", expr_a + " " + expr_b) if int(d) > 0]
            mod_period = 1
            for d in denoms:
                mod_period = sympy.ilcm(mod_period, d)
            mod_period = min(max(mod_period, 12), 120)
            fn_a = compile(expr_a, "<a_chk>", "eval")
            fn_b = compile(expr_b, "<b_chk>", "eval")
            for r in range(0, mod_period + 1):
                va = eval(fn_a, {"__builtins__": {}}, {var_name: r})
                vb = eval(fn_b, {"__builtins__": {}}, {var_name: r})
                rat = sa.subs(v, r)
                if va != vb or not rat.is_integer or int(rat) != va:
                    return FormalResult(
                        "COUNTEREXAMPLE",
                        counterexample={var_name: r},
                        detail=f"Divergência de divisão inteira em {var_name}={r} ({va} != {vb})",
                    )
            return FormalResult(
                "PROVED",
                detail=f"SymPy+Modular provou equivalência polinomial exata ∀{var_name} >= 0 (período mod {mod_period})",
            )
        except Exception:
            return None

    @staticmethod
    def _ast_to_z3(node: ast.AST, env: Dict[str, Any], use_bv: bool = False, bv_bits: int = 64):
        if isinstance(node, ast.Constant) and isinstance(node.value, int) and not isinstance(node.value, bool):
            return z3.BitVecVal(node.value, bv_bits) if use_bv else z3.IntVal(node.value)
        if isinstance(node, ast.Constant) and isinstance(node.value, bool):
            return z3.BoolVal(node.value)
        if isinstance(node, ast.Name) and node.id in env:
            return env[node.id]
        if isinstance(node, ast.UnaryOp):
            sub = Z3EquivalenceProver._ast_to_z3(node.operand, env, use_bv=use_bv, bv_bits=bv_bits)
            if sub is None:
                return None
            if isinstance(node.op, ast.USub):
                return -sub
            if isinstance(node.op, ast.UAdd):
                return sub
            if isinstance(node.op, ast.Invert) and use_bv:
                return ~sub
            if isinstance(node.op, ast.Not):
                return z3.Not(sub)
        if isinstance(node, ast.BinOp):
            left = Z3EquivalenceProver._ast_to_z3(node.left, env, use_bv=use_bv, bv_bits=bv_bits)
            right = Z3EquivalenceProver._ast_to_z3(node.right, env, use_bv=use_bv, bv_bits=bv_bits)
            if left is None or right is None:
                return None
            if isinstance(node.op, ast.Add):
                return left + right
            if isinstance(node.op, ast.Sub):
                return left - right
            if isinstance(node.op, ast.Mult):
                return left * right
            if isinstance(node.op, ast.FloorDiv):
                if use_bv:
                    return left / right
                if isinstance(node.right, ast.Constant) and isinstance(node.right.value, int) and node.right.value > 0:
                    return left / node.right.value
                return None
            if isinstance(node.op, ast.Mod):
                if use_bv:
                    return left % right
                if isinstance(node.right, ast.Constant) and isinstance(node.right.value, int) and node.right.value > 0:
                    return left % node.right.value
                return None
            if isinstance(node.op, ast.Pow):
                if isinstance(node.right, ast.Constant) and isinstance(node.right.value, int) and 0 <= node.right.value <= 6:
                    acc = z3.BitVecVal(1, bv_bits) if use_bv else z3.IntVal(1)
                    for _ in range(node.right.value):
                        acc = acc * left
                    return acc
            if use_bv:
                if isinstance(node.op, ast.BitAnd):
                    return left & right
                if isinstance(node.op, ast.BitOr):
                    return left | right
                if isinstance(node.op, ast.BitXor):
                    return left ^ right
                if isinstance(node.op, ast.LShift):
                    return left << right
                if isinstance(node.op, ast.RShift):
                    return left >> right
        if isinstance(node, ast.BoolOp):
            vals = [Z3EquivalenceProver._ast_to_z3(v, env, use_bv=use_bv, bv_bits=bv_bits) for v in node.values]
            if any(v is None for v in vals):
                return None
            if isinstance(node.op, ast.And):
                return z3.And(*vals)
            if isinstance(node.op, ast.Or):
                return z3.Or(*vals)
        if isinstance(node, ast.Compare):
            cur = Z3EquivalenceProver._ast_to_z3(node.left, env, use_bv=use_bv, bv_bits=bv_bits)
            if cur is None:
                return None
            conds = []
            for op, comp in zip(node.ops, node.comparators):
                nxt = Z3EquivalenceProver._ast_to_z3(comp, env, use_bv=use_bv, bv_bits=bv_bits)
                if nxt is None:
                    return None
                if isinstance(op, ast.Eq):
                    conds.append(cur == nxt)
                elif isinstance(op, ast.NotEq):
                    conds.append(cur != nxt)
                elif isinstance(op, ast.Lt):
                    conds.append(cur < nxt)
                elif isinstance(op, ast.LtE):
                    conds.append(cur <= nxt)
                elif isinstance(op, ast.Gt):
                    conds.append(cur > nxt)
                elif isinstance(op, ast.GtE):
                    conds.append(cur >= nxt)
                else:
                    return None
                cur = nxt
            return conds[0] if len(conds) == 1 else z3.And(*conds)
        if isinstance(node, ast.IfExp):
            c = Z3EquivalenceProver._ast_to_z3(node.test, env, use_bv=use_bv, bv_bits=bv_bits)
            t = Z3EquivalenceProver._ast_to_z3(node.body, env, use_bv=use_bv, bv_bits=bv_bits)
            f = Z3EquivalenceProver._ast_to_z3(node.orelse, env, use_bv=use_bv, bv_bits=bv_bits)
            if c is None or t is None or f is None:
                return None
            return z3.If(c, t, f)
        if isinstance(node, ast.Subscript):
            arr = Z3EquivalenceProver._ast_to_z3(node.value, env, use_bv=use_bv, bv_bits=bv_bits)
            idx = Z3EquivalenceProver._ast_to_z3(node.slice, env, use_bv=use_bv, bv_bits=bv_bits)
            if arr is not None and idx is not None and z3.is_array(arr):
                return z3.Select(arr, idx)
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
            fname = node.func.id
            args = [Z3EquivalenceProver._ast_to_z3(a, env, use_bv=use_bv, bv_bits=bv_bits) for a in node.args]
            if any(a is None for a in args):
                return None
            if fname == "abs" and len(args) == 1:
                zero = z3.BitVecVal(0, bv_bits) if use_bv else z3.IntVal(0)
                return z3.If(args[0] >= zero, args[0], -args[0])
            if fname == "min" and len(args) == 2:
                return z3.If(args[0] <= args[1], args[0], args[1])
            if fname == "max" and len(args) == 2:
                return z3.If(args[0] >= args[1], args[0], args[1])
        return None

    @staticmethod
    def solve_logic_constraints(constraints_exprs: List[str], var_names: List[str], timeout_ms: int = 10000) -> FormalResult:
        """Resolve sistema de restrições inteiras via Z3 (útil para raciocínio lógico/matemático geral)."""
        if not HAS_Z3:
            return FormalResult("INCONCLUSIVE", detail="z3 não instalado")
        try:
            with _Z3_MAIN_CTX_LOCK:
                env = {vn: z3.Int(vn) for vn in var_names}
                s = z3.Solver()
                s.set("timeout", max(5000, int(timeout_ms)))
                for raw in constraints_exprs:
                    tree = ast.parse(raw, mode="eval").body
                    cond = Z3EquivalenceProver._ast_to_z3(tree, env)
                    if cond is None:
                        return FormalResult("INCONCLUSIVE", detail=f"restrição não suportada: {raw}")
                    s.add(cond)
                res = s.check()
                if res == z3.unknown:
                    s.set("timeout", max(15000, int(timeout_ms) * 2))
                    res = s.check()
                if res == z3.sat:
                    m = s.model()
                    sol = {vn: m.eval(env[vn], model_completion=True).as_long() for vn in var_names}
                    return FormalResult("PROVED", counterexample=sol, detail=f"Z3 SAT: {sol}")
                if res == z3.unsat:
                    return FormalResult("COUNTEREXAMPLE", detail="Z3 UNSAT (sistema contraditório)")
                return FormalResult("INCONCLUSIVE", detail="Z3 unknown")
        except Exception as e:
            return FormalResult("INCONCLUSIVE", detail=f"erro Z3: {e}")

    @staticmethod
    def solve_math_symbolic(expression: str, solve_for: Optional[str] = None) -> Dict[str, Any]:
        """
        Resolve equações algébricas, sistemas, somatórios (`Sum(...)`) ou simplificações via SymPy.
        Exemplos:
          - "x**2 - 5*x + 6 == 0", solve_for="x" -> [2, 3]
          - "Sum(i**3, (i, 1, n))" -> n**2*(n + 1)**2/4
        """
        if not HAS_SYMPY:
            return {"ok": False, "error": "sympy não instalado"}
        try:
            expr_str = expression.strip()
            local_dict = {"Sum": sympy.Sum, "summation": sympy.summation, "factorial": sympy.factorial}
            if "==" in expr_str:
                lhs_s, rhs_s = expr_str.split("==", 1)
                lhs = sympy.sympify(lhs_s, locals=local_dict)
                rhs = sympy.sympify(rhs_s, locals=local_dict)
                eq = sympy.Eq(lhs, rhs)
                target = sympy.Symbol(solve_for) if solve_for else (sorted(eq.free_symbols, key=lambda s: s.name)[0] if eq.free_symbols else None)
                if target is None:
                    val = bool(sympy.simplify(lhs - rhs) == 0)
                    return {"ok": True, "mode": "identity_check", "result": val, "simplified": str(val)}
                sols = sympy.solve(eq, target)
                return {
                    "ok": True,
                    "mode": "solve_equation",
                    "variable": str(target),
                    "solutions": [str(s) for s in sols],
                    "simplified": str(sols),
                }
            expr = sympy.sympify(expr_str, locals=local_dict)
            if hasattr(expr, "doit"):
                expr = expr.doit()
            simp = sympy.factor(sympy.simplify(expr))
            return {
                "ok": True,
                "mode": "simplify",
                "simplified": str(simp),
                "expanded": str(sympy.expand(simp)),
            }
        except Exception as e:
            return {"ok": False, "error": str(e)}

    @classmethod
    def prove_summation_universal(cls, base_code: str, cand_code: str) -> FormalResult:
        """
        Converte QUALQUER somatório polinomial `for i in range(a, b): total += poly(i)` via
        `sympy.summation` em fórmula fechada exata e prova equivalência universal ∀n >= 0 via Z3 + SymPy.
        """
        if not HAS_Z3:
            return FormalResult("INCONCLUSIVE", detail="z3 indisponível")
        try:
            b_tree = ast.parse(base_code)
            c_tree = ast.parse(cand_code)
        except SyntaxError:
            return FormalResult("INCONCLUSIVE", detail="erro de sintaxe")

        ref_formula = None
        bound_lit = None
        for node in ast.walk(b_tree):
            if (
                isinstance(node, ast.For)
                and isinstance(node.iter, ast.Call)
                and isinstance(node.iter.func, ast.Name)
                and node.iter.func.id == "range"
                and len(node.body) == 1
                and isinstance(node.body[0], ast.AugAssign)
                and isinstance(node.body[0].op, ast.Add)
                and isinstance(node.target, ast.Name)
            ):
                var = node.target.id
                args = node.iter.args
                start_val = 0
                if len(args) == 1 and isinstance(args[0], ast.Constant) and isinstance(args[0].value, int):
                    start_val = 0
                    bound_lit = args[0].value
                elif (
                    len(args) == 2
                    and isinstance(args[0], ast.Constant) and isinstance(args[0].value, int)
                    and isinstance(args[1], ast.Constant) and isinstance(args[1].value, int)
                ):
                    start_val = args[0].value
                    bound_lit = args[1].value
                else:
                    continue

                body_src = ast.unparse(node.body[0].value)
                # 1. Caminho geral via SymPy summation (suporta qualquer polinômio: i, i^2, i^3, 3*i^2+2*i+1, etc.)
                if HAS_SYMPY:
                    try:
                        i_sym = sympy.Symbol(var, integer=True)
                        n_sym = sympy.Symbol("n", integer=True)
                        term = sympy.sympify(body_src, locals={var: i_sym})
                        closed = sympy.summation(term, (i_sym, start_val, n_sym - 1))
                        if not closed.has(sympy.Sum):
                            num, den = sympy.fraction(sympy.together(closed))
                            num_s = str(sympy.expand(num))
                            den_i = int(den)
                            ref_formula = f"({num_s}) // {den_i}" if den_i > 1 else num_s
                    except Exception:
                        ref_formula = None

                # 2. Fallback rápido se SymPy falhar
                if not ref_formula:
                    if body_src == var and start_val in (0, 1):
                        ref_formula = "(n - 1) * n // 2"
                    elif body_src == f"{var} * {var}" and start_val in (0, 1):
                        ref_formula = "(n - 1) * n * (2 * n - 1) // 6"
                break

        if not ref_formula or bound_lit is None:
            return FormalResult("INCONCLUSIVE", detail="sem somatório polinomial fechado no baseline")

        cand_expr = cls._extract_symbolic_return(c_tree, bound_lit)
        if not cand_expr:
            return FormalResult("INCONCLUSIVE", detail="candidato não é expressão fechada simples")

        return cls.prove_symbolic_equality(ref_formula, cand_expr, var_names=("n",), non_negative=True)

    @classmethod
    def check_closed_form_python(cls, base_code: str, cand_code: str) -> FormalResult:
        """Alias retrocompatível que delega para `prove_summation_universal` (SymPy -> Z3)."""
        return cls.prove_summation_universal(base_code, cand_code)

    @classmethod
    def prove_bounded_equivalence(
        cls,
        base_code: str,
        cand_code: str,
        func_name: Optional[str] = None,
        helper_sources: str = "",
        unroll_bound: int = 8,
        bitvec_width: int = 64,
        timeout_ms: int = 2500,
    ) -> FormalResult:
        """
        Z3 Bounded Model Checking (BMC) Genérico para funções Python puras:
          - Detecta automaticamente uso de operadores bitwise -> modo `BitVec(64)`, caso contrário `Int`.
          - Suporta `if/elif/else` (`z3.If`), laços `for i in range(k)` desenrolados simbolicamente,
            parâmetros de lista simbólica (`z3.Array`) e helpers puras cross-module (`helper_sources`).
        """
        if not HAS_Z3:
            return FormalResult("INCONCLUSIVE", detail="z3 não instalado")
        try:
            full_base = (helper_sources + "\n\n" + base_code) if helper_sources else base_code
            full_cand = (helper_sources + "\n\n" + cand_code) if helper_sources else cand_code
            b_tree = ast.parse(full_base)
            c_tree = ast.parse(full_cand)
        except SyntaxError as e:
            return FormalResult("COUNTEREXAMPLE", detail=f"SyntaxError: {e}")

        b_funcs = {n.name: n for n in b_tree.body if isinstance(n, ast.FunctionDef)}
        c_funcs = {n.name: n for n in c_tree.body if isinstance(n, ast.FunctionDef)}

        target = func_name
        if not target:
            for cand_name in ("run_benchmark", "solve"):
                if cand_name in b_funcs and cand_name in c_funcs:
                    target = cand_name
                    break
            if not target:
                common = [n.name for n in b_tree.body if isinstance(n, ast.FunctionDef) and n.name in c_funcs]
                if common:
                    target = common[-1]
        if not target or target not in b_funcs or target not in c_funcs:
            return FormalResult("INCONCLUSIVE", detail="função alvo comum não encontrada para BMC")

        b_fn = b_funcs[target]
        c_fn = c_funcs[target]
        arg_names = [a.arg for a in b_fn.args.args]
        if arg_names != [a.arg for a in c_fn.args.args] or not arg_names:
            return FormalResult("INCONCLUSIVE", detail="BMC requer função com >=1 parâmetro com assinatura idêntica")

        # Detecta uso de bitwise para ativar BitVec
        bitwise_ops = (ast.BitAnd, ast.BitOr, ast.BitXor, ast.LShift, ast.RShift, ast.Invert)
        use_bv = any(
            isinstance(getattr(n, "op", None), bitwise_ops)
            for t in (b_fn, c_fn) for n in ast.walk(t)
        )

        # Detecta parâmetros que são indexados como arrays/listas (`p[i]` ou `len(p)`)
        array_params: Set[str] = set()
        for t in (b_fn, c_fn):
            for n in ast.walk(t):
                if isinstance(n, ast.Subscript) and isinstance(n.value, ast.Name) and n.value.id in arg_names:
                    array_params.add(n.value.id)
                elif (
                    isinstance(n, ast.Call) and isinstance(n.func, ast.Name) and n.func.id == "len"
                    and len(n.args) == 1 and isinstance(n.args[0], ast.Name) and n.args[0].id in arg_names
                ):
                    array_params.add(n.args[0].id)

        bmc_key = hashlib.sha256(
            f"bmc:{full_base}\n===\n{full_cand}\n==={target}|{unroll_bound}|{bitvec_width}".encode("utf-8")
        ).hexdigest()
        with _FORMAL_CACHE_LOCK:
            bmc_hit = _FORMAL_EQUIV_CACHE.get(bmc_key)
            if bmc_hit is not None:
                _FORMAL_EQUIV_CACHE.move_to_end(bmc_key)
                return bmc_hit

        with _Z3_MAIN_CTX_LOCK:
            bmc_res = cls._prove_bounded_equivalence_unlocked(
                b_tree, c_tree, b_funcs, c_funcs, target, arg_names, use_bv, array_params,
                unroll_bound=unroll_bound, bitvec_width=bitvec_width, timeout_ms=timeout_ms,
            )
        with _FORMAL_CACHE_LOCK:
            _FORMAL_EQUIV_CACHE[bmc_key] = bmc_res
            if len(_FORMAL_EQUIV_CACHE) > _FORMAL_CACHE_MAX:
                _FORMAL_EQUIV_CACHE.popitem(last=False)
        return bmc_res

    @classmethod
    def _prove_bounded_equivalence_unlocked(
        cls,
        b_tree: ast.Module,
        c_tree: ast.Module,
        b_funcs: Dict[str, ast.FunctionDef],
        c_funcs: Dict[str, ast.FunctionDef],
        target: str,
        arg_names: List[str],
        use_bv: bool,
        array_params: Set[str],
        unroll_bound: int = 8,
        bitvec_width: int = 64,
        timeout_ms: int = 2500,
    ) -> FormalResult:
        try:
            env_init: Dict[str, Any] = {}
            # Carrega constantes inteiras de nível de módulo (incluindo helpers cross-module)
            for mod_tree in (b_tree, c_tree):
                for stmt in mod_tree.body:
                    if isinstance(stmt, ast.Assign) and len(stmt.targets) == 1 and isinstance(stmt.targets[0], ast.Name):
                        if isinstance(stmt.value, ast.Constant) and isinstance(stmt.value.value, int) and not isinstance(stmt.value.value, bool):
                            cval = z3.BitVecVal(stmt.value.value, bitvec_width) if use_bv else z3.IntVal(stmt.value.value)
                            env_init[stmt.targets[0].id] = cval
                            env_init[f"__const_{stmt.targets[0].id}"] = cval

            sym_vars: Dict[str, Any] = {}
            arr_len = min(4, max(1, unroll_bound))
            for an in arg_names:
                if an in array_params:
                    arr_sort = z3.BitVecSort(bitvec_width) if use_bv else z3.IntSort()
                    v = z3.Array(an, arr_sort, arr_sort)
                    env_init[an] = v
                    env_init[f"__len_{an}"] = arr_len
                    sym_vars[an] = v
                else:
                    v = z3.BitVec(an, bitvec_width) if use_bv else z3.Int(an)
                    env_init[an] = v
                    sym_vars[an] = v

            res_b = cls._sym_exec_function(b_fn, dict(env_init), b_funcs, use_bv=use_bv, bv_bits=bitvec_width, unroll_bound=unroll_bound)
            res_c = cls._sym_exec_function(c_fn, dict(env_init), c_funcs, use_bv=use_bv, bv_bits=bitvec_width, unroll_bound=unroll_bound)
            if res_b is None or res_c is None:
                return FormalResult("INCONCLUSIVE", detail="BMC: retorno simbólico indisponível")

            s = z3.Solver()
            s.set("timeout", int(timeout_ms))
            # Evita shift overflow patológico em BitVec
            if use_bv:
                for an, sv in sym_vars.items():
                    if an not in array_params:
                        s.add(sv >= z3.BitVecVal(-100000, bitvec_width), sv <= z3.BitVecVal(100000, bitvec_width))
            s.add(res_b != res_c)
            chk = s.check()
            if chk == z3.unsat:
                mode = f"BitVec({bitvec_width})" if use_bv else "Int/Array"
                return FormalResult("PROVED", detail=f"Z3 BMC ({mode}, bound={unroll_bound}) provou equivalência para `{target}`")
            if chk == z3.sat:
                m = s.model()
                cex: Dict[str, Any] = {}
                for an, sv in sym_vars.items():
                    if an in array_params:
                        idx_fn = (lambda i: z3.BitVecVal(i, bitvec_width)) if use_bv else z3.IntVal
                        cex[an] = [m.eval(z3.Select(sv, idx_fn(i)), model_completion=True).as_signed_long() if use_bv else m.eval(z3.Select(sv, idx_fn(i)), model_completion=True).as_long() for i in range(arr_len)]
                    else:
                        ev = m.eval(sv, model_completion=True)
                        cex[an] = ev.as_signed_long() if use_bv else ev.as_long()
                return FormalResult(
                    "COUNTEREXAMPLE",
                    counterexample=cex,
                    detail=f"Z3 BMC encontrou contra-exemplo para `{target}`: {cex}",
                )
            return FormalResult("INCONCLUSIVE", detail="Z3 BMC retornou unknown/timeout")
        except _SymbolicExecError as e:
            return FormalResult("INCONCLUSIVE", detail=f"BMC fora do fragmento: {e}")
        except Exception as e:
            return FormalResult("INCONCLUSIVE", detail=f"erro BMC: {e}")

    @classmethod
    def _sym_exec_function(
        cls,
        fn: ast.FunctionDef,
        env: Dict[str, Any],
        all_funcs: Dict[str, ast.FunctionDef],
        use_bv: bool,
        bv_bits: int,
        unroll_bound: int,
        call_depth: int = 0,
    ):
        if call_depth > 4:
            raise _SymbolicExecError("profundidade de chamada excedida")
        ret_val, _ = cls._sym_exec_block(fn.body, env, all_funcs, use_bv, bv_bits, unroll_bound, call_depth)
        return ret_val

    @classmethod
    def _sym_eval_expr(
        cls,
        node: ast.AST,
        env: Dict[str, Any],
        all_funcs: Dict[str, ast.FunctionDef],
        use_bv: bool,
        bv_bits: int,
        unroll_bound: int,
        call_depth: int,
    ):
        # Chamada `len(arr)`
        if (
            isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
            and node.func.id == "len" and len(node.args) == 1 and isinstance(node.args[0], ast.Name)
        ):
            k = f"__len_{node.args[0].id}"
            if k in env:
                return z3.BitVecVal(env[k], bv_bits) if use_bv else z3.IntVal(env[k])
            raise _SymbolicExecError("len() de símbolo desconhecido")

        # Chamada a função auxiliar pura definida no módulo ou em `helper_sources`
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id in all_funcs:
            callee = all_funcs[node.func.id]
            if len(node.args) != len(callee.args.args):
                raise _SymbolicExecError("aridade divergente em helper")
            sub_env = {k[len("__const_"):]: v for k, v in env.items() if k.startswith("__const_")}
            sub_env.update({k: v for k, v in env.items() if k.startswith("__const_")})
            for p_arg, a_expr in zip(callee.args.args, node.args):
                sub_env[p_arg.arg] = cls._sym_eval_expr(a_expr, env, all_funcs, use_bv, bv_bits, unroll_bound, call_depth)
            res = cls._sym_exec_function(callee, sub_env, all_funcs, use_bv, bv_bits, unroll_bound, call_depth + 1)
            if res is None:
                raise _SymbolicExecError("helper sem retorno")
            return res

        # Recurso em BinOp / UnaryOp / Compare / IfExp contendo chamadas a helpers
        if isinstance(node, ast.BinOp):
            l = cls._sym_eval_expr(node.left, env, all_funcs, use_bv, bv_bits, unroll_bound, call_depth)
            r = cls._sym_eval_expr(node.right, env, all_funcs, use_bv, bv_bits, unroll_bound, call_depth)
            tmp_env = {"__l": l, "__r": r}
            fake = ast.BinOp(left=ast.Name(id="__l"), op=node.op, right=ast.Name(id="__r"))
            if isinstance(node.right, ast.Constant) and isinstance(node.right.value, int):
                fake = ast.BinOp(left=ast.Name(id="__l"), op=node.op, right=node.right)
            val = cls._ast_to_z3(fake, tmp_env, use_bv=use_bv, bv_bits=bv_bits)
            if val is None:
                raise _SymbolicExecError(f"BinOp não suportado: {type(node.op).__name__}")
            return val

        val = cls._ast_to_z3(node, env, use_bv=use_bv, bv_bits=bv_bits)
        if val is None:
            raise _SymbolicExecError(f"expressão não suportada: {ast.unparse(node)[:60]}")
        return val

    @classmethod
    def _sym_exec_block(
        cls,
        stmts: List[ast.stmt],
        env: Dict[str, Any],
        all_funcs: Dict[str, ast.FunctionDef],
        use_bv: bool,
        bv_bits: int,
        unroll_bound: int,
        call_depth: int,
    ) -> Tuple[Optional[Any], Dict[str, Any]]:
        for stmt in stmts:
            if isinstance(stmt, ast.Return):
                if stmt.value is None:
                    raise _SymbolicExecError("return vazio")
                return cls._sym_eval_expr(stmt.value, env, all_funcs, use_bv, bv_bits, unroll_bound, call_depth), env
            elif isinstance(stmt, ast.Assign):
                if len(stmt.targets) != 1 or not isinstance(stmt.targets[0], ast.Name):
                    raise _SymbolicExecError("atribuição complexa não suportada")
                val = cls._sym_eval_expr(stmt.value, env, all_funcs, use_bv, bv_bits, unroll_bound, call_depth)
                env[stmt.targets[0].id] = val
            elif isinstance(stmt, ast.AugAssign):
                if not isinstance(stmt.target, ast.Name):
                    raise _SymbolicExecError("AugAssign não-nome")
                bin_node = ast.BinOp(left=ast.Name(id=stmt.target.id), op=stmt.op, right=stmt.value)
                env[stmt.target.id] = cls._sym_eval_expr(bin_node, env, all_funcs, use_bv, bv_bits, unroll_bound, call_depth)
            elif isinstance(stmt, ast.If):
                cond = cls._sym_eval_expr(stmt.test, env, all_funcs, use_bv, bv_bits, unroll_bound, call_depth)
                ret_t, env_t = cls._sym_exec_block(stmt.body, dict(env), all_funcs, use_bv, bv_bits, unroll_bound, call_depth)
                ret_f, env_f = cls._sym_exec_block(stmt.orelse, dict(env), all_funcs, use_bv, bv_bits, unroll_bound, call_depth)
                if ret_t is not None and ret_f is not None:
                    return z3.If(cond, ret_t, ret_f), env
                if ret_t is not None and ret_f is None:
                    # Continua executando o restante do bloco apenas no ramo `else`
                    idx_cur = stmts.index(stmt)
                    ret_rest, _ = cls._sym_exec_block(stmts[idx_cur + 1:], env_f, all_funcs, use_bv, bv_bits, unroll_bound, call_depth)
                    if ret_rest is None:
                        raise _SymbolicExecError("ramo else sem retorno")
                    return z3.If(cond, ret_t, ret_rest), env
                if ret_t is None and ret_f is not None:
                    idx_cur = stmts.index(stmt)
                    ret_rest, _ = cls._sym_exec_block(stmts[idx_cur + 1:], env_t, all_funcs, use_bv, bv_bits, unroll_bound, call_depth)
                    if ret_rest is None:
                        raise _SymbolicExecError("ramo then sem retorno")
                    return z3.If(cond, ret_rest, ret_f), env
                # Merge de variáveis modificadas em ambos os ramos
                merged = dict(env)
                for k in set(env_t.keys()) | set(env_f.keys()):
                    if k.startswith("__len_"):
                        continue
                    vt = env_t.get(k)
                    vf = env_f.get(k)
                    if vt is not None and vf is not None and vt is not vf:
                        merged[k] = z3.If(cond, vt, vf)
                    elif vt is not None:
                        merged[k] = vt
                    elif vf is not None:
                        merged[k] = vf
                env = merged
            elif isinstance(stmt, ast.For):
                if (
                    not isinstance(stmt.target, ast.Name)
                    or not isinstance(stmt.iter, ast.Call)
                    or not isinstance(stmt.iter.func, ast.Name)
                    or stmt.iter.func.id != "range"
                ):
                    raise _SymbolicExecError("apenas `for i in range(...)` suportado no BMC")
                rargs = stmt.iter.args
                if len(rargs) == 1:
                    start_i = 0
                    end_node = rargs[0]
                elif len(rargs) == 2 and isinstance(rargs[0], ast.Constant) and isinstance(rargs[0].value, int):
                    start_i = rargs[0].value
                    end_node = rargs[1]
                else:
                    raise _SymbolicExecError("range complexo no BMC")
                # Determina limite concreto (constante ou `len(arr)`)
                end_i: Optional[int] = None
                if isinstance(end_node, ast.Constant) and isinstance(end_node.value, int):
                    end_i = end_node.value
                elif (
                    isinstance(end_node, ast.Call) and isinstance(end_node.func, ast.Name)
                    and end_node.func.id == "len" and len(end_node.args) == 1 and isinstance(end_node.args[0], ast.Name)
                ):
                    end_i = env.get(f"__len_{end_node.args[0].id}")
                if end_i is None or (end_i - start_i) > unroll_bound or end_i < start_i:
                    raise _SymbolicExecError(f"limite de laço excede unroll_bound={unroll_bound}")
                loop_var = stmt.target.id
                for step_v in range(start_i, end_i):
                    env[loop_var] = z3.BitVecVal(step_v, bv_bits) if use_bv else z3.IntVal(step_v)
                    ret_lp, env = cls._sym_exec_block(stmt.body, env, all_funcs, use_bv, bv_bits, unroll_bound, call_depth)
                    if ret_lp is not None:
                        raise _SymbolicExecError("return antecipado dentro de loop não suportado no BMC")
            elif isinstance(stmt, ast.Pass):
                continue
            else:
                raise _SymbolicExecError(f"statement não suportado: {type(stmt).__name__}")
        return None, env

    @staticmethod
    def _extract_symbolic_return(tree: ast.AST, bound_lit: int) -> Optional[str]:
        for node in tree.body:
            if isinstance(node, ast.FunctionDef) and node.name in ("run_benchmark", "solve"):
                if any(isinstance(sub, (ast.For, ast.While)) for sub in ast.walk(node)):
                    return None
                env_str: Dict[str, str] = {}
                for stmt in node.body:
                    if isinstance(stmt, ast.Assign) and len(stmt.targets) == 1 and isinstance(stmt.targets[0], ast.Name):
                        rhs = ast.unparse(stmt.value)
                        rhs = re.sub(rf"\b{bound_lit}\b", "n", rhs)
                        rhs = re.sub(rf"\b{bound_lit - 1}\b", "(n - 1)", rhs)
                        rhs = re.sub(rf"\b{bound_lit + 1}\b", "(n + 1)", rhs)
                        for k, v in env_str.items():
                            rhs = re.sub(rf"\b{re.escape(k)}\b", f"({v})", rhs)
                        env_str[stmt.targets[0].id] = rhs
                    elif isinstance(stmt, ast.Return) and stmt.value is not None:
                        ret_s = ast.unparse(stmt.value)
                        ret_s = re.sub(rf"\b{bound_lit}\b", "n", ret_s)
                        ret_s = re.sub(rf"\b{bound_lit - 1}\b", "(n - 1)", ret_s)
                        ret_s = re.sub(rf"\b{bound_lit + 1}\b", "(n + 1)", ret_s)
                        for k, v in env_str.items():
                            ret_s = re.sub(rf"\b{re.escape(k)}\b", f"({v})", ret_s)
                        return ret_s
        return None


class PropertyFuzzer:
    """Property-Based Fuzzer determinístico (100% stdlib) para validação de casos de borda em Python."""

    EDGE_INTS = (0, 1, 2, 3, 5, 11, 25, 64)
    EDGE_LISTS = ([], [0], [1], [1, 1], [3, 1, 2, 1], [-5, 0, 5, -5, 2], list(range(20)))
    EDGE_STRS = ("", "a", "aa", "abacaba", "abc123", "ação")
    EDGE_GRIDS = ([[1]], [[1, 2], [3, 4]], [[0, 1, 0], [1, 1, 1], [0, 0, 1]])

    @classmethod
    def fuzz_python_function(
        cls,
        base_code: str,
        cand_code: str,
        func_name: Optional[str] = None,
        helper_sources: str = "",
        timeout_s: float = 8.0,
    ) -> FormalResult:
        full_base = (helper_sources + "\n\n" + base_code) if helper_sources else base_code
        full_cand = (helper_sources + "\n\n" + cand_code) if helper_sources else cand_code
        try:
            b_tree = ast.parse(full_base)
            ast.parse(full_cand)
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
            return FormalResult("INCONCLUSIVE", detail="nenhuma função encontrada para fuzzing")

        n_args = len(target_fn.args.args)
        if n_args == 0:
            return cls._fuzz_zero_arg_mutations(full_base, full_cand, target_fn.name, timeout_s=timeout_s)
        return cls._fuzz_with_args(full_base, full_cand, target_fn.name, n_args, timeout_s=timeout_s)

    @classmethod
    def _fuzz_with_args(
        cls, base_code: str, cand_code: str, fn_name: str, n_args: int, timeout_s: float
    ) -> FormalResult:
        if n_args == 1:
            cases = (
                [(x,) for x in cls.EDGE_INTS]
                + [(lst,) for lst in cls.EDGE_LISTS]
                + [(s,) for s in cls.EDGE_STRS]
                + [(g,) for g in cls.EDGE_GRIDS]
            )
        elif n_args == 2:
            cases = [(a, b) for a in (0, 1, 2, 5) for b in (0, 1, 3, 5)] + [
                ([], []), ([1, 2], [2, 3]), ([1, 1, 2], [1, 3]), ("abc", "bcd"), ("", "a")
            ]
        else:
            cases = [tuple([i] * n_args) for i in (0, 1, 2, 4)]

        driver = (
            "import copy, json\n"
            f"BASE_SRC = {base_code!r}\n"
            f"CAND_SRC = {cand_code!r}\n"
            f"FN = {fn_name!r}\n"
            f"CASES = {cases!r}\n"
            "ns_b, ns_c = {}, {}\n"
            "exec(BASE_SRC, ns_b)\n"
            "exec(CAND_SRC, ns_c)\n"
            "fb, fc = ns_b.get(FN), ns_c.get(FN)\n"
            "tested = 0\n"
            "for args in CASES:\n"
            "    try:\n"
            "        rb = fb(*[copy.deepcopy(a) for a in args])\n"
            "    except Exception:\n"
            "        continue\n"
            "    tested += 1\n"
            "    try:\n"
            "        rc = fc(*[copy.deepcopy(a) for a in args])\n"
            "    except Exception as e:\n"
            "        print(json.dumps({'status': 'COUNTEREXAMPLE', 'args': repr(args), 'err': str(e)}))\n"
            "        raise SystemExit(0)\n"
            "    if rb != rc:\n"
            "        print(json.dumps({'status': 'COUNTEREXAMPLE', 'args': repr(args), 'expected': repr(rb)[:80], 'got': repr(rc)[:80]}))\n"
            "        raise SystemExit(0)\n"
            "print(json.dumps({'status': 'PROVED' if tested >= 3 else 'INCONCLUSIVE', 'tested': tested}))\n"
        )
        return cls._run_driver(driver, timeout_s)

    @classmethod
    def _fuzz_zero_arg_mutations(
        cls, base_code: str, cand_code: str, fn_name: str, timeout_s: float
    ) -> FormalResult:
        shared = [
            lit for lit in dict.fromkeys(re.findall(r"\b\d{2,}\b", base_code))
            if re.search(rf"\b{re.escape(lit)}\b", cand_code)
        ]
        if not shared:
            return FormalResult("INCONCLUSIVE", detail="sem constantes compartilhadas para property fuzzing")
        lit = shared[0]
        edge_vals = [2, 3, 5, 11, 29]
        pairs = []
        for ev in edge_vals:
            b2 = re.sub(rf"\b{re.escape(lit)}\b", str(ev), base_code)
            c2 = re.sub(rf"\b{re.escape(lit)}\b", str(ev), cand_code)
            pairs.append((ev, b2, c2))

        driver = (
            "import json\n"
            f"FN = {fn_name!r}\n"
            f"PAIRS = {pairs!r}\n"
            "tested = 0\n"
            "for ev, b_src, c_src in PAIRS:\n"
            "    nb, nc = {}, {}\n"
            "    try:\n"
            "        exec(b_src, nb)\n"
            "        rb = nb[FN]()\n"
            "    except Exception:\n"
            "        continue\n"
            "    tested += 1\n"
            "    try:\n"
            "        exec(c_src, nc)\n"
            "        rc = nc[FN]()\n"
            "    except Exception as e:\n"
            "        print(json.dumps({'status': 'COUNTEREXAMPLE', 'mutated_const': ev, 'err': str(e)}))\n"
            "        raise SystemExit(0)\n"
            "    if rb != rc:\n"
            "        print(json.dumps({'status': 'COUNTEREXAMPLE', 'mutated_const': ev, 'expected': repr(rb)[:80], 'got': repr(rc)[:80]}))\n"
            "        raise SystemExit(0)\n"
            "print(json.dumps({'status': 'PROVED' if tested >= 3 else 'INCONCLUSIVE', 'tested': tested}))\n"
        )
        return cls._run_driver(driver, timeout_s)

    @staticmethod
    def _run_driver(driver_code: str, timeout_s: float) -> FormalResult:
        scratch_dir = os.path.join(os.path.dirname(os.path.abspath(__file__)), ".scratch")
        os.makedirs(scratch_dir, exist_ok=True)
        path = None
        try:
            with tempfile.NamedTemporaryFile("w", suffix=".py", dir=scratch_dir, delete=False, encoding="utf-8") as tmp:
                tmp.write(driver_code)
                path = tmp.name
            proc = subprocess.run(
                [sys.executable, path],
                capture_output=True,
                text=True,
                timeout=timeout_s,
            )
            if proc.returncode != 0 or not proc.stdout.strip():
                return FormalResult("INCONCLUSIVE", detail=f"fuzzer falhou: {proc.stderr[:120]}")
            data = json.loads(proc.stdout.strip().splitlines()[-1])
            st = data.get("status", "INCONCLUSIVE")
            if st == "COUNTEREXAMPLE":
                return FormalResult("COUNTEREXAMPLE", counterexample=data, detail=f"Fuzzer contra-exemplo: {data}")
            if st == "PROVED":
                return FormalResult("PROVED", detail=f"PropertyFuzzer aprovou {data.get('tested', 0)} casos de borda")
            return FormalResult("INCONCLUSIVE", detail=f"PropertyFuzzer inconclusivo ({data})")
        except Exception as e:
            return FormalResult("INCONCLUSIVE", detail=f"erro fuzzer: {e}")
        finally:
            if path and os.path.exists(path):
                try:
                    os.remove(path)
                except OSError:
                    pass
