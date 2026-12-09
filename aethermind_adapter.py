#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
AetherMind <-> ForgeCore Unified Reasoning & Optimization Adapter.

Integra o motor deliberativo AetherMind Universal Reasoning Engine
ao pipeline de 5 estágios do ForgeCore:
  - Estágio 2: AetherMindProposerAgent com crivo AST e amostragem verificada.
  - Pré-filtragem de sintaxe e semântica antes de acionar o juiz nativo.
  - Raciocínio estruturado para síntese de código em Python, C, C++ e Rust.
"""

import ast
import concurrent.futures
import json
import os
import re
import sys
import time
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Dict, List, Optional, Tuple, Any

# Garante acesso aos módulos de raciocínio do AetherMind
AETHERMIND_ROOT = Path(r"F:\AetherMind_Universal_Reasoning_Engine")
if str(AETHERMIND_ROOT) not in sys.path:
    sys.path.insert(0, str(AETHERMIND_ROOT))

FORGECORE_ROOT = Path(r"F:\tools\forge_core")
if str(FORGECORE_ROOT) not in sys.path:
    sys.path.insert(0, str(FORGECORE_ROOT))

from orchestrator import ImmutableManifest, ProposerAgent
from universal_slicer import extract_hot_slice, stitch_slice
from semantic_invariants import SemanticFlowAnalyzer
from symbolic_mcts import SymbolicMCTS
from trajectory_memory import TrajectoryMemory
from repo_callgraph import RepoCallGraph
from hw_telemetry import HWTelemetry


def inner_whiles_present(node: ast.AST) -> bool:
    return any(isinstance(n, ast.While) for n in ast.walk(node))


class FunctionChunkDiffSlicer:
    """
    Fatiamento cirúrgico para arquivos longos (> 1.5 KB):
      1) Extrai a função/trecho com maior densidade de laços aninhados.
      2) Suporta emissão tanto em bloco completo quanto em `<<<<<<< SEARCH / ======= / >>>>>>> REPLACE`
         aplicado de forma atômica via `DiffSearchReplaceEngine`.
    """

    @staticmethod
    def extract_hot_function_chunk(code: str, lang: str = "python", max_chars: int = 2400) -> Tuple[str, str, int, int]:
        lines = code.splitlines()
        if len(code) <= max_chars:
            return code, "", 1, len(lines)
        l = (lang or "python").lower()
        if l in ("python", "python3"):
            try:
                tree = ast.parse(code)
                best_fn = None
                best_score = -1
                for node in ast.walk(tree):
                    if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                        loops = sum(1 for n in ast.walk(node) if isinstance(n, (ast.For, ast.While)))
                        span = (getattr(node, "end_lineno", node.lineno) - node.lineno + 1)
                        score = loops * 20 + span
                        if score > best_score:
                            best_score = score
                            best_fn = node
                if best_fn is not None:
                    s = max(1, best_fn.lineno)
                    e = min(len(lines), getattr(best_fn, "end_lineno", s))
                    chunk = "\n".join(lines[s - 1:e])
                    if len(chunk) <= max_chars + 800:
                        return chunk, best_fn.name, s, e
            except Exception:
                pass
        # Generic brace/indent window fallback around hottest loop keyword
        hot_idx = 0
        for idx, ln in enumerate(lines):
            if re.search(r"\b(for|while)\s*\(", ln) or re.match(r"^\s*(for|while)\b", ln):
                hot_idx = idx
                break
        half = 35
        s = max(1, hot_idx + 1 - 12)
        e = min(len(lines), hot_idx + 1 + half)
        return "\n".join(lines[s - 1:e]), "hot_window", s, e

    @staticmethod
    def apply_patch_or_block(original_code: str, candidate_or_diff: str, lang: str = "python") -> str:
        if "<<<<<<< SEARCH" in candidate_or_diff and ">>>>>>> REPLACE" in candidate_or_diff:
            try:
                from evolver_cascade import DiffSearchReplaceEngine

                eng = DiffSearchReplaceEngine()
                res = eng.apply_diff(original_code, candidate_or_diff, lang=lang)
                if res.ok and res.files:
                    return next(iter(res.files.values()))
            except Exception:
                pass
        return candidate_or_diff


class CognitiveBottleneckAnalyzer:
    """
    Racionalizador Estrutural Pré-Inferência (AST & Lexical Cognitive Scaffolding).
    Analisa estaticamente o bloco quente para identificar gargalos assintóticos
    e injeta um plano algorítmico explícito que permite até a modelos compactos (0.6B)
    executarem transformações O(N^2)->O(N), O(N*sqrt(N))->Crivo e O(N)->O(1) sem alucinar.
    """

    @classmethod
    def analyze(cls, code: str, lang: str = "python") -> str:
        l = (lang or "python").lower()
        hints: List[str] = []
        if l in ("python", "python3"):
            hints.extend(cls._analyze_python_ast(code))
        elif l in ("c", "cpp"):
            hints.extend(cls._analyze_c_cpp(code))

        hints.append(
            "RESTRIÇÃO INVARIANTE: NÃO importe bibliotecas externas (proibido numpy, scipy, os, sys). "
            "Use apenas estruturas nativas da linguagem e preserve exatamente o nome da função e o tipo retornado."
        )
        return "\n".join(f"- {h}" for h in hints)

    @classmethod
    def _analyze_python_ast(cls, code: str) -> List[str]:
        out: List[str] = []
        try:
            tree = ast.parse(code)
        except SyntaxError:
            return out

        for node in ast.walk(tree):
            if not isinstance(node, ast.For):
                continue

            # 1. Detecta busca linear `in` / `not in` dentro de loop
            for sub in ast.walk(node):
                if isinstance(sub, ast.Compare) and any(
                    isinstance(op, (ast.In, ast.NotIn)) for op in sub.ops
                ):
                    is_not_in = any(isinstance(op, ast.NotIn) for op in sub.ops)
                    if is_not_in and ".append(" in code:
                        out.append(
                            "GARGALO O(N^2) DETECTADO (Deduplicação via lista `if x not in seen: seen.append(x)`): "
                            "Substitua o laço inteiro por conjunto hash O(N): se o retorno for `len(seen)`, "
                            "use diretamente `return len(set(colecao))`; se retornar a lista, use `list(dict.fromkeys(colecao))`."
                        )
                    else:
                        out.append(
                            "GARGALO O(N*M) DETECTADO (Busca linear `x in b` dentro de laço `for`): "
                            "Converta a coleção consultada para `set` ANTES do laço (ex: `b_set = set(b)`) "
                            "e consulte `if x in b_set:` em O(1), reduzindo o tempo total para O(N)."
                        )
                    break

            # 2. Detecta laço duplo aninhado de soma de pares (Two-Sum)
            inner_fors = [
                n for n in ast.walk(node)
                if isinstance(n, ast.For) and n is not node
            ]
            if inner_fors:
                src_seg = ast.unparse(node) if hasattr(ast, "unparse") else code
                has_sum_compare = any(
                    isinstance(c, ast.Compare) and isinstance(c.left, ast.BinOp)
                    and isinstance(c.left.op, ast.Add)
                    for c in ast.walk(node)
                )
                has_pair_equal = bool(re.search(r"\[\s*i\s*\]\s*==\s*\w+\[\s*j\s*\]", src_seg)) or \
                    bool(re.search(r"\w+\[\s*j\s*\]\s*==\s*\w+\[\s*i\s*\]", src_seg))
                has_divisor_scan = (
                    "% d == 0" in src_seg or "% k == 0" in src_seg or "% j == 0" in src_seg
                ) and not has_sum_compare and not inner_whiles_present(node)
                if has_pair_equal and not has_sum_compare:
                    out.append(
                        "GARGALO O(N^2) DETECTADO (Contagem de pares iguais `a[i] == a[j]` com duplo laço): "
                        "Conte frequências em UMA passagem e some combinações C(f,2):\n"
                        "    freq = {}\n"
                        "    for x in arr:\n"
                        "        freq[x] = freq.get(x, 0) + 1\n"
                        "    return sum(f * (f - 1) // 2 for f in freq.values())"
                    )
                elif has_divisor_scan:
                    ext_bound = "LIMITE_EXTERNO"
                    if (
                        isinstance(node.iter, ast.Call)
                        and isinstance(node.iter.func, ast.Name)
                        and node.iter.func.id == "range"
                        and node.iter.args
                    ):
                        ext_bound = ast.unparse(node.iter.args[-1])
                    out.append(
                        "GARGALO O(N^2) DETECTADO (Soma de divisores testando `n % d == 0` em duplo laço): "
                        "Use crivo de divisores O(N log N) com o limite exato do range externo:\n"
                        f"    N = {ext_bound}\n"
                        "    sums = [0] * N\n"
                        "    for d in range(1, N):\n"
                        "        for m in range(d, N, d):\n"
                        "            sums[m] += d\n"
                        "    return sum(sums)"
                    )
                elif has_sum_compare:
                    out.append(
                        "GARGALO O(N^2) DETECTADO (Duplo laço aninhado comparando soma de pares `a + b == target`): "
                        "Elimine o segundo laço usando uma tabela hash de frequências em uma única passagem O(N):\n"
                        "    freq = {}\n"
                        "    cnt = 0\n"
                        "    for x in nums:\n"
                        "        cnt += freq.get(target - x, 0)\n"
                        "        freq[x] = freq.get(x, 0) + 1\n"
                        "    return cnt"
                    )

            # 3. Detecta teste de primalidade por divisão (while d * d <= n / n % d == 0)
            inner_whiles = [n for n in ast.walk(node) if isinstance(n, ast.While)]
            if inner_whiles or ("%" in code and "*" in code):
                src_seg = ast.unparse(node) if hasattr(ast, "unparse") else code
                if "%" in src_seg and ("* d" in src_seg or "d *" in src_seg):
                    upper_bound = "12000"
                    if (
                        isinstance(node.iter, ast.Call)
                        and isinstance(node.iter.func, ast.Name)
                        and node.iter.func.id == "range"
                        and node.iter.args
                    ):
                        upper_bound = ast.unparse(node.iter.args[-1])
                    out.append(
                        "GARGALO O(N*sqrt(N)) DETECTADO (Contagem de primos por divisão tentativa): "
                        "Substitua TODO o laço de primos pelo Crivo de Eratóstenes O(N log log N) com `bytearray`:\n"
                        "    def run_benchmark():\n"
                        f"        n = {upper_bound}\n"
                        "        if n <= 2: return 0\n"
                        "        sieve = bytearray(b'\\x01') * n\n"
                        "        sieve[0:2] = b'\\x00\\x00'\n"
                        "        for i in range(2, int(n ** 0.5) + 1):\n"
                        "            if sieve[i]:\n"
                        "                sieve[i*i:n:i] = bytearray(len(range(i*i, n, i)))\n"
                        "        return sum(sieve)"
                    )

        # --- Novas famílias (fora de laços específicos) ---
        for fn in [n for n in ast.walk(tree) if isinstance(n, ast.FunctionDef)]:
            self_calls = [
                c for c in ast.walk(fn)
                if isinstance(c, ast.Call) and isinstance(c.func, ast.Name) and c.func.id == fn.name
            ]
            if len(self_calls) >= 2:
                extra_fns = [
                    d.name for d in tree.body
                    if isinstance(d, ast.FunctionDef) and d.name != fn.name
                ]
                keep_msg = (
                    f" e mantenha intactas as funções {', '.join(extra_fns)} no arquivo final"
                    if extra_fns else ""
                )
                if len(fn.args.args) >= 2:
                    arg_names = ", ".join(a.arg for a in fn.args.args)
                    out.append(
                        f"GARGALO DP EXPONENCIAL DETECTADO (Subproblemas sobrepostos em `{fn.name}({arg_names})`): "
                        f"Memoize `{fn.name}` usando `from functools import lru_cache` com `@lru_cache(maxsize=None)` "
                        f"(ou tabela DP iterativa bottom-up) mantendo exatamente a assinatura `{fn.name}({arg_names})`{keep_msg}."
                    )
                else:
                    out.append(
                        f"GARGALO EXPONENCIAL DETECTADO (Recursão dupla `{fn.name}` recalcula subproblemas): "
                        f"Reescreva `{fn.name}` de forma ITERATIVA O(N) mantendo a mesma assinatura e os mesmos casos base{keep_msg}, ex.:\n"
                        f"    def {fn.name}(n):\n"
                        "        if n < 2: return n\n"
                        "        a, b = 0, 1\n"
                        "        for _ in range(2, n + 1):\n"
                        "            a, b = b, a + b\n"
                        "        return b"
                    )
        # Detecta concatenação quadrática de strings (`s += ...` dentro de for)
        str_vars = {
            t.id for n in ast.walk(tree)
            if isinstance(n, ast.Assign) and isinstance(n.value, ast.Constant) and isinstance(n.value.value, str)
            for t in n.targets if isinstance(t, ast.Name)
        }
        for node in ast.walk(tree):
            if not isinstance(node, ast.For):
                continue
            for sub in ast.walk(node):
                if (
                    isinstance(sub, ast.AugAssign) and isinstance(sub.op, ast.Add)
                    and isinstance(sub.target, ast.Name)
                    and (sub.target.id in str_vars or (isinstance(sub.value, ast.Constant) and isinstance(sub.value.value, str)))
                ):
                    out.append(
                        f"GARGALO O(N^2) DETECTADO (Concatenação repetida de string `{sub.target.id} += ...` em laço): "
                        "Substitua por `''.join(...)` ou multiplicação direta de string em O(N) preservando exatamente o retorno."
                    )
                    break
        for node in ast.walk(tree):
            if not isinstance(node, ast.For):
                continue
            for sub in ast.walk(node):
                if (isinstance(sub, ast.Call) and isinstance(sub.func, ast.Attribute)
                        and sub.func.attr in ("count", "index")):
                    col_name = ast.unparse(sub.func.value) if hasattr(ast, "unparse") else "arr"
                    if sub.func.attr == "count":
                        out.append(
                            f"GARGALO O(N*M) DETECTADO (`{col_name}.count(...)` linear dentro de laço): "
                            f"Pré-compute UMA vez antes do laço: `freq = {{}}; "
                            f"for _x in {col_name}: freq[_x] = freq.get(_x, 0) + 1` "
                            f"e dentro do laço substitua `{col_name}.count(v)` por `freq.get(v, 0)` (nunca `freq[v]` direto)."
                        )
                    else:
                        out.append(
                            f"GARGALO O(N*M) DETECTADO (`{col_name}.index(...)` linear dentro de laço): "
                            f"Pré-compute UMA vez antes do laço: `pos = {{v: i for i, v in reversed(list(enumerate({col_name})))}}` "
                            f"e dentro do laço substitua `{col_name}.index(x)` por `pos[x]` em O(1)."
                        )
                    break
                if (isinstance(sub, ast.Call) and isinstance(sub.func, ast.Name)
                        and sub.func.id in ("max", "min", "sum", "sorted") and len(sub.args) == 1
                        and isinstance(sub.args[0], ast.Name)):
                    loop_vars = {t.id for t in ast.walk(node.target) if isinstance(t, ast.Name)}
                    assigned = {
                        t.id for a in ast.walk(node) if isinstance(a, (ast.Assign, ast.AugAssign))
                        for t in ast.walk(a) if isinstance(t, ast.Name) and isinstance(t.ctx, ast.Store)
                    }
                    if sub.args[0].id not in loop_vars and sub.args[0].id not in assigned:
                        out.append(
                            f"GARGALO INVARIANTE DETECTADO (`{sub.func.id}({sub.args[0].id})` recalculado a cada iteração): "
                            f"Calcule `{sub.func.id}({sub.args[0].id})` UMA vez ANTES do laço, guarde em variável e reutilize."
                        )
                        break
            # soma de prefixo recalculada: sum(arr[:i]) / sum(arr[:i+1])
            for sub in ast.walk(node):
                if (isinstance(sub, ast.Call) and isinstance(sub.func, ast.Name) and sub.func.id == "sum"
                        and sub.args and isinstance(sub.args[0], ast.Subscript)
                        and isinstance(sub.args[0].slice, ast.Slice)):
                    sl_node = sub.args[0].slice
                    upper_str = ast.unparse(sl_node.upper) if sl_node.upper else "i"
                    arr_name = ast.unparse(sub.args[0].value)
                    if "+ 1" in upper_str or "+1" in upper_str:
                        order_msg = f"PRIMEIRO faça `run += {arr_name}[i]` e DEPOIS `total += run`"
                    else:
                        order_msg = (
                            f"Como `{arr_name}[:{upper_str}]` é exclusivo, faça PRIMEIRO `total += run` "
                            f"e DEPOIS `run += {arr_name}[i]`"
                        )
                    out.append(
                        f"GARGALO O(N^2) DETECTADO (`sum({arr_name}[:{upper_str}])` recalcula soma de prefixo): "
                        f"Preserve integralmente a criação de `{arr_name} = ...` antes do laço, inicialize `run = 0` "
                        f"e substitua o corpo do laço: {order_msg}."
                    )
                    break

        return list(dict.fromkeys(out))

    @classmethod
    def _analyze_c_cpp(cls, code: str) -> List[str]:
        out: List[str] = []
        if re.search(r"\[\s*i\s*\]\s*==\s*\w+\[\s*j\s*\]", code):
            out.append(
                "GARGALO O(N^2) DETECTADO (Contagem de pares iguais `a[i] == a[j]` em C++): "
                "Mantenha `#include <iostream>`, `#include <vector>`, a declaração de `n`/`m` e a inicialização do vetor `a` intactas; "
                "adicione `#include <unordered_map>` e substitua APENAS o duplo laço por:\n"
                "    std::unordered_map<int, long long> freq;\n"
                "    for (int i = 0; i < m; ++i) ++freq[a[i]];\n"
                "    long long cnt = 0;\n"
                "    for (const auto& kv : freq) cnt += kv.second * (kv.second - 1) / 2;"
            )
        if re.search(r"\b\w+\s*\*\s*\w+\s*<=\s*\w+", code) and "%" in code:
            cout_m = re.search(r"(std::cout\s*<<[^;]+;|printf\s*\([^;]+;)", code)
            out_stmt = cout_m.group(1) if cout_m else 'std::cout << count << "\\n";'
            lim_m = re.search(r"limit\s*=\s*(\d+)", code)
            lim_decl = f"volatile int limit = {lim_m.group(1)};" if lim_m else "int lim = limit;"
            out.append(
                "GARGALO O(N*sqrt(N)) DETECTADO (Contagem de primos por divisão tentativa em C/C++): "
                "Substitua TODO o corpo de `int main()` pelo Crivo de Eratóstenes O(N log log N) mantendo a saída exata:\n"
                "    #include <vector>\n"
                "    int main() {\n"
                f"        {lim_decl}\n"
                "        int lim = limit;\n"
                "        std::vector<char> is_prime(lim, 1);\n"
                "        int count = 0;\n"
                "        for (int i = 2; i < lim; ++i) {\n"
                "            if (is_prime[i]) {\n"
                "                ++count;\n"
                "                for (long long j = 1LL * i * i; j < lim; j += i) is_prime[j] = 0;\n"
                "            }\n"
                "        }\n"
                f"        {out_stmt}\n"
                "        return 0;\n"
                "    }"
            )
        if "endl" in code or ("cin" in code or "cout" in code):
            out.append(
                "GARGALO DE I/O C++ DETECTADO: Substitua `std::endl` por `'\\n'` e use `std::ios_base::sync_with_stdio(false); std::cin.tie(NULL);`."
            )
        return out


class AetherMindCodeSieve:
    """Crivo sintático e semântico do AetherMind para pré-avaliação determinística."""

    @staticmethod
    def verify_python(code: str, expected_func: Optional[str] = None) -> Tuple[bool, str]:
        """Verifica se o código Python compila na AST e contém a função esperada (se requerida)."""
        try:
            tree = ast.parse(code)
        except SyntaxError as e:
            return False, f"SyntaxError na AST: {e}"

        if expected_func:
            found_func = any(
                isinstance(node, ast.FunctionDef) and node.name == expected_func
                for node in tree.body
            )
            if not found_func:
                return False, f"Função `{expected_func}` ausente no código gerado."

        if "input(" not in code and "stdin" not in code and "print(" not in code:
            # Permitido apenas quando o chamador não requer script stdin/stdout (`require_io=False`)
            pass
        return True, "Sintaxe AST e contrato estrutural validados"

    @staticmethod
    def verify_python_contract(code: str, original_code: str, expected_func: Optional[str] = None) -> Tuple[bool, str]:
        ok, msg = AetherMindCodeSieve.verify_python(code, expected_func=expected_func)
        if not ok:
            return False, msg
        if not expected_func and ("input(" in original_code or "sys.stdin" in original_code) and "print(" in original_code:
            if not (("input(" in code or "stdin" in code) and "print(" in code):
                return False, "Candidato removeu I/O padrão (stdin/stdout) do script competitivo"
        return True, msg

        return True, "AST válida"

    @staticmethod
    def verify_c_cpp(code: str, lang: str = "c") -> Tuple[bool, str]:
        """Verifica integridade básica de blocos ignorando strings, chars e comentários."""
        if not code or len(code.strip()) == 0:
            return False, "Código vazio"

        # Remove comentários e literais para não confundir '}' dentro de strings/comentários
        stripped = re.sub(
            r'//[^\n]*|/\*.*?\*/|"(?:\\.|[^"\\])*"|\'(?:\\.|[^\'\\])*\'',
            " ",
            code,
            flags=re.DOTALL,
        )
        brackets = {')': '(', '}': '{', ']': '['}
        stack = []
        for char in stripped:
            if char in "({[":
                stack.append(char)
            elif char in ")}]":
                if not stack or stack[-1] != brackets[char]:
                    return False, f"Desbalanceamento de delimitadores: '{char}' inesperado"
                stack.pop()

        if stack:
            return False, f"Delimitadores não fechados: {stack}"

        return True, "Estrutura C/C++ íntegra"


class AetherMindProposerAgent(ProposerAgent):
    """
    Agente Proponente Avançado:
    Une as estratégias clássicas de otimização do ForgeCore
    à cadeia de amostragem verificada (Verified Sampler) do AetherMind.
    """

    STRATEGIES = [
        "Estratégia A (Vetorização e SIMD Contíguo): Elimine overhead escalar substituindo loops lentos por operações vetoriais contíguas, unrolling ou bitwise.",
        "Estratégia B (Redução Algorítmica e Matemática): Derive a fórmula fechada, reduza a complexidade assintótica O(N)->O(1) ou empregue crivo/memoização estrutural.",
        "Estratégia C (Minimalismo de Memória e Cache Line): Reduza alocações no heap, use registros locais, geradores in-place e alinhamento de cache.",
    ]

    @staticmethod
    def _extract_code_block(text: str) -> str:
        """Extrai bloco de código com cercas ``` ou limpa prefixos de linguagem do modelo."""
        match = re.search(r"```[a-zA-Z0-9_+\-]*[ \t]*\r?\n?(.*?)```", text, re.DOTALL)
        if match:
            return match.group(1).strip()
        cleaned = text.strip()
        cleaned = re.sub(r"^(?:```)?(?:python|py|c\+\+|cpp|c|rust):?[ \t]*\r?\n", "", cleaned, flags=re.IGNORECASE)
        cleaned = re.sub(r"\s*```\s*$", "", cleaned)
        return cleaned.strip()

    def __init__(self, manifest: Optional[ImmutableManifest] = None, proxy_url: Optional[str] = None,
                 base_url: Optional[str] = None, timeout_s: Optional[int] = None,
                 max_tokens: Optional[int] = None, api_key: Optional[str] = None,
                 model_name: Optional[str] = None):
        if manifest is None:
            manifest = ImmutableManifest(str(FORGECORE_ROOT / "manifest.json"))
        super().__init__(manifest)
        env_url = os.environ.get("AETHERMIND_LLM_URL") or os.environ.get("AETHERMIND_PROXY_URL")
        if base_url:
            self.proxy_url = base_url if base_url.endswith("/chat/completions") else f"{base_url.rstrip('/')}/chat/completions"
        else:
            self.proxy_url = proxy_url or env_url or "http://127.0.0.1:8088/v1/chat/completions"
        self.api_key = api_key or os.environ.get("AETHERMIND_API_KEY", "")
        self._explicit_model = model_name or os.environ.get("AETHERMIND_MODEL")
        self.profile = self._discover_model_profile()
        if timeout_s is not None:
            self.cfg["timeout_s"] = timeout_s
        else:
            self.cfg["timeout_s"] = max(60, int(self.profile["default_max_tokens"] / 10) + 25)
        if max_tokens is not None:
            self.cfg["max_tokens"] = max_tokens
        else:
            self.cfg["max_tokens"] = self.profile["default_max_tokens"]
        self.sieve = AetherMindCodeSieve()
        self.mcts = SymbolicMCTS()
        self.trajectory_memory = TrajectoryMemory(str(FORGECORE_ROOT / ".scratch"))
        self.stats = {
            "proposals_generated": 0,
            "sieve_passed": 0,
            "sieve_rejected": 0,
            "sliced_calls": 0,
            "prm_pruned": 0,
            "mcts_repairs": 0,
            "crossovers_done": 0,
            "plansearch_calls": 0,
            "tokens_used": 0,
            "model_profile": self.profile,
        }

    def record_win(self, original_code: str, winning_code: str, strategy: str,
                   speedup: float, lang: str = "python") -> None:
        """Persiste trajetória vencedora na memória episódica para transferência zero-shot."""
        prof = SemanticFlowAnalyzer.analyze(original_code, lang=lang)
        self.trajectory_memory.record_trajectory(
            lang=lang,
            signature_key=prof.signature_key,
            bottleneck_tags=prof.bottleneck_tags,
            strategy=strategy,
            repair_hint=f"Reduziu {prof.complexity_hint} via {strategy[:80]}",
            speedup=speedup,
        )

    def record_failure(self, original_code: str, strategy: str, error_pattern: str,
                       lang: str = "python", counterexample: Optional[Dict[str, Any]] = None) -> None:
        """Persiste anti-padrão negativo na memória episódica para calibrar o PRM Híbrido."""
        prof = SemanticFlowAnalyzer.analyze(original_code, lang=lang)
        self.trajectory_memory.record_failure(
            lang=lang,
            signature_key=prof.signature_key,
            bottleneck_tags=prof.bottleneck_tags,
            strategy=strategy,
            error_pattern=error_pattern,
            counterexample=counterexample,
        )

    def _run_plansearch_proposals(
        self,
        hot_block: str,
        cognitive_scaffold: str,
        fence: str,
        is_compact_model: bool,
    ) -> List[Tuple[str, str]]:
        """
        PlanSearch 2-Estágios (inspirado em OptiLLM plansearch.py):
          Estágio 1: gera 3 observações algorítmicas independentes sobre o problema.
          Estágio 2: combina e deriva um plano de 2ª ordem e sintetiza o código otimizado.
        """
        self.stats["plansearch_calls"] += 1
        mid = str(self.profile.get("model_id", "")).lower()
        hint = "\n/no_think" if (is_compact_model and "qwen3" in mid) else ""
        obs_sys = "Você é um arquiteto de algoritmos. Liste exatamente 3 observações algorítmicas curtas e não-óbvias."
        obs_usr = (
            f"Analise o código {fence.upper()} abaixo e produza 3 observações concisas sobre invariantes, "
            f"estruturas de dados e redução de complexidade:\n```{fence}\n{hot_block}\n```\n"
            f"<COGNITIVE_SCAFFOLD>\n{cognitive_scaffold}\n</COGNITIVE_SCAFFOLD>{hint}"
        )
        raw_obs = self._call_aethermind_llm(obs_sys, obs_usr, 0.5, max_tokens_override=320)
        if not raw_obs:
            return []

        synth_sys = (
            f"Você é o AetherMind PlanSearch Synthesizer ({fence.upper()}). "
            f"Derive uma estratégia combinada a partir das observações e retorne APENAS ```{fence} ... ```."
        )
        synth_usr = (
            f"Observações derivadas (PlanSearch Estágio 1->2):\n{raw_obs[:700]}\n\n"
            f"Código original:\n```{fence}\n{hot_block}\n```\n\n"
            f"<COGNITIVE_SCAFFOLD>\n{cognitive_scaffold}\n</COGNITIVE_SCAFFOLD>\n"
            f"Sintetize a implementação {fence.upper()} ótima preservando assinatura e semântica:{hint}"
        )
        cand = self._call_aethermind_llm(synth_sys, synth_usr, 0.35)
        if not cand:
            return []
        return [("PlanSearch[2-stage:obs->derived->code]", cand)]

    def _discover_model_profile(self) -> Dict[str, Any]:
        """Consulta /v1/models (quando acessível) e adapta contexto/tokens a qualquer LLM e escala."""
        n_ctx = int(os.environ.get("AETHERMIND_CTX_LEN", "0") or 0)
        model_id = self._explicit_model or self.cfg.get("model", "default")
        n_params = 0

        models_url = re.sub(r"/chat/completions/?$", "/models", self.proxy_url)
        headers = {"Content-Type": "application/json"}
        if self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"
        try:
            req = urllib.request.Request(models_url, headers=headers, method="GET")
            parsed = urllib.parse.urlparse(models_url)
            if parsed.hostname in ("127.0.0.1", "localhost", "::1"):
                opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
                with opener.open(req, timeout=2.0) as resp:
                    info = json.loads(resp.read().decode("utf-8"))
            else:
                with urllib.request.urlopen(req, timeout=2.0) as resp:
                    info = json.loads(resp.read().decode("utf-8"))
            items = info.get("data") or info.get("models") or []
            if items and isinstance(items, list):
                first = items[0]
                if not self._explicit_model:
                    model_id = first.get("id") or first.get("model") or model_id
                meta = first.get("meta") or {}
                if not n_ctx:
                    n_ctx = int(meta.get("n_ctx") or first.get("context_length") or 0)
                n_params = int(meta.get("n_params") or 0)
        except Exception:
            pass

        if not n_ctx:
            n_ctx = 2048 if ("0.6b" in str(model_id).lower() or "1b" in str(model_id).lower()) else 4096

        # Margem de segurança: ~42% do n_ctx (~3 chars/token) para prompt do trecho quente
        max_input_chars = min(6500, max(1200, int(n_ctx * 0.42 * 3.0)))
        default_max_tokens = min(1400, max(550, int(n_ctx * 0.35)))
        return {
            "model_id": model_id,
            "n_ctx": n_ctx,
            "n_params": n_params,
            "max_input_chars": max_input_chars,
            "default_max_tokens": default_max_tokens,
        }

    def _call_local_llm(self, system_prompt: str, user_prompt: str, temp: float) -> str:
        """Sobrescreve ProposerAgent._call_local_llm para que o Estágio 4 (Distiller) use a rota AetherMind."""
        return self._call_aethermind_llm(system_prompt, user_prompt, temp)

    def _call_aethermind_llm(self, system_prompt: str, user_prompt: str, temp: float,
                             max_tokens_override: Optional[int] = None,
                             timeout_override: Optional[float] = None) -> str:
        """Invoca qualquer endpoint OpenAI-compatible (local llama.cpp / vLLM / Ollama / cloud)."""
        target_urls = [
            self.proxy_url,
            self.cfg["url"],
            "http://127.0.0.1:8088/v1/chat/completions",
            "http://127.0.0.1:8080/v1/chat/completions",
        ]

        seen = set()
        unique_urls = []
        for u in target_urls:
            if u and u not in seen:
                seen.add(u)
                unique_urls.append(u)

        payload = {
            "model": self.profile.get("model_id", "default"),
            "messages": [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_prompt},
            ],
            "temperature": temp,
            "max_tokens": max_tokens_override if max_tokens_override is not None else self.cfg.get("max_tokens", 768),
        }

        timeout_s = float(timeout_override if timeout_override is not None else self.cfg.get("timeout_s", 45))
        headers = {"Content-Type": "application/json"}
        if self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"

        def _post_once(url: str, body: Dict[str, Any]) -> Dict[str, Any]:
            parsed = urllib.parse.urlparse(url)
            is_local = parsed.hostname in ("127.0.0.1", "localhost", "::1")
            last_err: Optional[Exception] = None
            for attempt in range(3):
                req = urllib.request.Request(
                    url,
                    data=json.dumps(body).encode("utf-8"),
                    headers=headers,
                    method="POST",
                )
                try:
                    if is_local:
                        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
                        with opener.open(req, timeout=timeout_s) as resp:
                            return json.loads(resp.read().decode("utf-8"))
                    with urllib.request.urlopen(req, timeout=timeout_s) as resp:
                        return json.loads(resp.read().decode("utf-8"))
                except Exception as exc:
                    last_err = exc
                    if attempt < 2 and is_local:
                        time.sleep(1.8 * (attempt + 1))
                        continue
                    raise
            raise last_err or RuntimeError("Falha de conexão com endpoint LLM")

        for url in unique_urls:
            try:
                result = _post_once(url, payload)
                msg = result["choices"][0]["message"]
                uso = result.get("usage") or {}
                tokens = int(uso.get("completion_tokens", 0) or 0)
                self.tokens_used += tokens
                self.stats["tokens_used"] += tokens
                self.calls += 1

                content = (msg.get("content") or "").strip()
                if not content and msg.get("reasoning_content"):
                    rc = msg["reasoning_content"]
                    match = re.search(r"```[a-zA-Z0-9_+\-]*[ \t]*\r?\n?(.*?)```", rc, re.DOTALL)
                    if match:
                        content = match.group(0)
                    else:
                        # Modelo de raciocínio estourou max_tokens pensando antes do código:
                        # refaz em modo emissão direta (universal para qualquer escala/modelo).
                        mid = str(self.profile.get("model_id", "")).lower()
                        direct_suffix = (
                            "\n/no_think"
                            if "qwen3" in mid
                            else "\nEmit ONLY the complete optimized code block directly without reasoning."
                        )
                        retry_payload = dict(payload)
                        retry_payload["messages"] = [
                            {"role": "system", "content": system_prompt},
                            {"role": "user", "content": user_prompt + direct_suffix},
                        ]
                        retry_res = _post_once(url, retry_payload)
                        r_msg = retry_res["choices"][0]["message"]
                        r_uso = retry_res.get("usage") or {}
                        r_tok = int(r_uso.get("completion_tokens", 0) or 0)
                        self.tokens_used += r_tok
                        self.stats["tokens_used"] += r_tok
                        self.calls += 1
                        content = (r_msg.get("content") or "").strip()

                return self._extract_code_block(content)
            except Exception:
                continue

        # Tier-1 Multi-Provider Failover (Ollama / Frontier ENV quando configurados)
        try:
            from multi_tier_router import MultiTierLLMRouter

            router = MultiTierLLMRouter(local_url=self.proxy_url.replace("/chat/completions", ""))
            if router.status().get("has_frontier_tier"):
                resp = router.chat_completion(
                    messages=[
                        {"role": "system", "content": system_prompt},
                        {"role": "user", "content": user_prompt},
                    ],
                    quadrant="Q4",
                    code_chars=len(user_prompt),
                    temperature=temp,
                    max_tokens=payload["max_tokens"],
                )
                msg = (resp.get("choices") or [{}])[0].get("message") or {}
                uso = resp.get("usage") or {}
                tokens = int(uso.get("completion_tokens", 0) or 0)
                self.tokens_used += tokens
                self.stats["tokens_used"] += tokens
                self.calls += 1
                raw_txt = (msg.get("content") or "").strip()
                if "<<<<<<< SEARCH" in raw_txt and ">>>>>>> REPLACE" in raw_txt:
                    return raw_txt
                return self._extract_code_block(raw_txt)
        except Exception:
            pass

        return ""

    def propose_parallel_candidates(
        self, original_code: str, feedback_log: str = "", lang: str = "python",
        target_file: Optional[str] = None,
        enable_plansearch: Optional[bool] = None,
        mcts_generations: Optional[int] = None,
        max_repairs_override: Optional[int] = None,
    ) -> List[Tuple[str, str]]:
        """
        Executa as estratégias de forma agnóstica ao modelo e tamanho do arquivo
        (via RepoCallGraph N-Hop + EVOLVE-BLOCK/Hot-Slice + PlanSearch + SymbolicMCTS Multi-Gen
        + MAP-Elites Crossover + Hybrid PRM + Z3 BMC + HWTelemetry TextGrad).
        """
        candidates: List[Tuple[str, str]] = []
        num_branches = min(self.hw.get("parallel_branches", 3), len(self.STRATEGIES))
        fence = {"c": "c", "cpp": "cpp", "rust": "rust"}.get(lang, "python")
        expected_func = None
        if lang == "python":
            try:
                orig_tree = ast.parse(original_code)
                for node in orig_tree.body:
                    if isinstance(node, ast.FunctionDef) and node.name in ("run_benchmark", "solve"):
                        expected_func = node.name
                        break
            except Exception:
                pass

        repo_ctx_str = ""
        pure_inline_bundle = ""
        if target_file:
            rc = RepoCallGraph.extract_repo_context(target_file, lang=lang, max_chars=1600, max_depth=3)
            repo_ctx_str = rc.context_summary
            pure_inline_bundle = rc.pure_inline_bundle

        sl = extract_hot_slice(
            original_code, lang=lang, max_chars=self.profile["max_input_chars"],
            extra_context=repo_ctx_str,
        )
        sliced = sl.mode != "full"
        if sliced:
            self.stats["sliced_calls"] += 1

        cognitive_scaffold = CognitiveBottleneckAnalyzer.analyze(sl.hot_block, lang=lang)
        sem_prof = SemanticFlowAnalyzer.analyze(sl.hot_block, lang=lang)
        trajectory_priors = self.trajectory_memory.format_priors_prompt(
            lang=lang,
            signature_key=sem_prof.signature_key,
            bottleneck_tags=sem_prof.bottleneck_tags,
            top_k=2,
        )
        # Injeção SOTA v5/v6: LEAP Principles destilados da memória episódica real
        try:
            from cognitive_decoding import LEAPPrincipleExtractor

            leap_ext = LEAPPrincipleExtractor(
                trajectory_path=str(FORGECORE_ROOT / ".scratch" / "trajectory_memory.json")
            )
            leap_res = leap_ext.extract_principles(
                lang=lang,
                tags=list(sem_prof.bottleneck_tags or []),
                max_principles=4,
            )
            if leap_res.principles_block and leap_res.trajectories_harvested > 0:
                trajectory_priors = f"{trajectory_priors}\n{leap_res.principles_block}\n"
                self.stats["leap_injected"] = self.stats.get("leap_injected", 0) + 1
        except Exception:
            pass
        is_compact_model = (
            self.profile.get("n_ctx", 4096) <= 2048
            or (0 < int(self.profile.get("n_params", 0) or 0) <= 1_800_000_000)
            or "0.6b" in str(self.profile.get("model_id", "")).lower()
        )

        def run_branch(idx: int) -> Tuple[str, str, str]:
            strategy = self.STRATEGIES[idx]
            scope_instr = (
                "Otimize APENAS a função/bloco quente fornecido abaixo preservando assinatura, globais e semântica; "
                if sliced else
                "Mantenha rigorosamente as assinaturas de funções e tipos de retorno para preservar 100% da semântica; "
            )
            sys_prompt = (
                f"Você é o AetherMind Universal Code Optimizer ({fence.upper()}).\n"
                "Sua meta é produzir código com máxima eficiência algorítmica, SIMD, I/O ou aritmética fechada.\n"
                f"{scope_instr}"
                "Siga rigorosamente o diagnóstico do <COGNITIVE_SCAFFOLD> e retorne APENAS o código "
                f"{fence.upper()} otimizado dentro de um bloco ```{fence} ... ```."
            )
            is_repair = bool(feedback_log)
            if is_repair:
                extra_repair_guidance = ""
                if "estruturalmente idêntico" in feedback_log:
                    extra_repair_guidance = (
                        "ATENÇÃO: Na rodada anterior você devolveu o mesmo código sem otimizar. "
                        "Aplique obrigatoriamente a transformação algorítmica descrita em <COGNITIVE_SCAFFOLD>.\n"
                    )
                elif "Divergência de saída" in feedback_log:
                    extra_repair_guidance = (
                        "ATENÇÃO: O código anterior produziu valor numérico diferente do original. "
                        "Corrija os limites do intervalo/laço para produzir exatamente a mesma saída.\n"
                    )
                fb_section = (
                    "<FEEDBACK>\n"
                    "O verificador determinístico apontou as seguintes falhas na rodada anterior:\n"
                    f"{feedback_log}\n"
                    f"{extra_repair_guidance}"
                    "</FEEDBACK>\n"
                    "Corrija exatamente os pontos acima mantendo 100% da semântica e assinaturas.\n\n"
                )
            else:
                fb_section = "Primeira rodada (código inicial).\n\n"

            ctx_block = (
                f"Contexto imutável (globais/headers visíveis no escopo):\n```{fence}\n{sl.context_hint}\n```\n\n"
                if sliced and sl.context_hint else ""
            )

            scaffold_block = f"{trajectory_priors}<COGNITIVE_SCAFFOLD>\n{cognitive_scaffold}\n</COGNITIVE_SCAFFOLD>\n\n"

            usr_prompt = (
                f"Aplique a diretriz: {strategy}\n\n"
                f"{fb_section}"
                f"{ctx_block}"
                f"Código Original Lento (NÃO repita este laço):\n```{fence}\n{sl.hot_block}\n```\n\n"
                f"{scaffold_block}"
                f"Emita agora o código {fence.upper()} otimizado seguindo o <COGNITIVE_SCAFFOLD>:"
            )

            branch_temps = (0.25, 0.5, 0.75) if is_repair else (0.3, 0.6, 0.8)
            temp = branch_temps[idx % len(branch_temps)]
            base_max_tok = int(self.cfg.get("max_tokens", 716))
            max_tok = max(900, base_max_tok + 300) if is_repair else base_max_tok
            t_out = max(75.0, float(self.cfg.get("timeout_s", 45)) + 30.0) if is_repair else None

            # Para modelos compactos (<=1.8B / n_ctx<=2048), o <COGNITIVE_SCAFFOLD> já fornece
            # a cadeia de raciocínio estrutural; suprimir divagação livre (/no_think) evita
            # esgotar max_tokens dentro de <think> e garante emissão rápida nos 3 ramos.
            mid = str(self.profile.get("model_id", "")).lower()
            direct_hint = "\n/no_think" if "qwen3" in mid else "\nEmit ONLY the code block directly."
            use_direct = is_compact_model
            prompt_use = usr_prompt + direct_hint if use_direct else usr_prompt
            raw_block = self._call_aethermind_llm(
                sys_prompt, prompt_use, temp,
                max_tokens_override=max_tok, timeout_override=t_out,
            )
            # Anti-Echo & Unresolved-Bottleneck In-Branch Guard:
            # Se o modelo compacto apenas copiou a AST/lógica original ou manteve o laço O(N*sqrt(N))
            # ignorando o <COGNITIVE_SCAFFOLD>, executa 1 re-emissão direcionada.
            is_echo = False
            if raw_block:
                norm_raw = re.sub(r"\s+", "", raw_block)
                norm_hot = re.sub(r"\s+", "", sl.hot_block)
                if norm_raw == norm_hot:
                    is_echo = True
                elif lang == "python":
                    try:
                        if ast.dump(ast.parse(raw_block)) == ast.dump(ast.parse(sl.hot_block)):
                            is_echo = True
                    except Exception:
                        pass
                if (
                    not is_echo
                    and "Crivo de Eratóstenes" in cognitive_scaffold
                    and "is_prime" not in raw_block
                    and "sieve" not in raw_block
                ):
                    is_echo = True
            if is_echo:
                anti_echo_prompt = (
                    "ERRO: Você manteve o laço lento original (`bool ok = true` / divisão tentativa)! "
                    "Substitua-o integralmente pela implementação de <COGNITIVE_SCAFFOLD> abaixo:\n\n"
                    f"<COGNITIVE_SCAFFOLD>\n{cognitive_scaffold}\n</COGNITIVE_SCAFFOLD>\n\n"
                    f"Emita APENAS o bloco ```{fence} ... ``` com a solução otimizada de <COGNITIVE_SCAFFOLD>."
                    f"{direct_hint if use_direct else ''}"
                )
                raw_block = self._call_aethermind_llm(
                    sys_prompt, anti_echo_prompt, 0.2,
                    max_tokens_override=max_tok, timeout_override=t_out,
                )
            if not raw_block:
                return strategy, "", ""
            if "<<<<<<< SEARCH" in raw_block and ">>>>>>> REPLACE" in raw_block:
                full_cand = FunctionChunkDiffSlicer.apply_patch_or_block(original_code, raw_block, lang=lang)
            else:
                full_cand = stitch_slice(sl, raw_block) if sliced else raw_block
            if lang == "cpp":
                for sym, hdr in (
                    ("std::cout", "<iostream>"),
                    ("std::cin", "<iostream>"),
                    ("std::vector", "<vector>"),
                    ("std::unordered_map", "<unordered_map>"),
                    ("std::sort", "<algorithm>"),
                    ("std::sqrt", "<cmath>"),
                ):
                    if sym in full_cand and hdr not in full_cand:
                        full_cand = f"#include {hdr}\n" + full_cand
            return strategy, raw_block, full_cand

        workers = 1 if is_compact_model else num_branches
        with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as executor:
            futures = [executor.submit(run_branch, i) for i in range(num_branches)]
            for fut in concurrent.futures.as_completed(futures):
                strat, raw_block, candidate_code = fut.result()
                if not candidate_code:
                    continue

                self.stats["proposals_generated"] += 1

                # Aplica o Crivo AetherMind (AST/Lexical Sieve): em fatias C/C++, valida
                # o bloco modificado pelo LLM para não falsamente reprovar macros de prefixo.
                if lang == "python":
                    if expected_func:
                        try:
                            cand_tree = ast.parse(candidate_code)
                            has_exp = any(
                                isinstance(n, ast.FunctionDef) and n.name == expected_func
                                for n in cand_tree.body
                            )
                            if not has_exp:
                                orig_tree = ast.parse(original_code)
                                for n in orig_tree.body:
                                    if isinstance(n, ast.FunctionDef) and n.name == expected_func:
                                        candidate_code = candidate_code.rstrip() + "\n\n" + ast.unparse(n) + "\n"
                                        break
                        except Exception:
                            pass
                    ok, reason = self.sieve.verify_python_contract(candidate_code, original_code, expected_func=expected_func)
                else:
                    target_check = raw_block if sliced else candidate_code
                    ok, reason = self.sieve.verify_c_cpp(target_check, lang)

                if ok:
                    self.stats["sieve_passed"] += 1
                    candidates.append((strat, candidate_code))
                else:
                    self.stats["sieve_rejected"] += 1

        use_plansearch = enable_plansearch if enable_plansearch is not None else (not is_compact_model)
        if use_plansearch:
            for ps_strat, ps_raw in self._run_plansearch_proposals(sl.hot_block, cognitive_scaffold, fence, is_compact_model):
                ps_full = stitch_slice(sl, ps_raw) if sliced else ps_raw
                if lang == "python":
                    ok_ps, _ = self.sieve.verify_python_contract(ps_full, original_code, expected_func=expected_func)
                else:
                    ok_ps, _ = self.sieve.verify_c_cpp(ps_raw if sliced else ps_full, lang)
                if ok_ps:
                    self.stats["sieve_passed"] += 1
                    candidates.append((ps_strat, ps_full))

        if candidates:
            # SOTA v6 ASTNoveltyJudge pre-dedup before MCTS/PRM scoring
            if len(candidates) > 1:
                try:
                    from evolver_cascade import ASTNoveltyJudge

                    judge = ASTNoveltyJudge()
                    deduped: List[Tuple[str, str]] = []
                    seen_bodies: List[str] = []
                    for s_name, c_body in candidates:
                        novel, _ = judge.is_novel(c_body, seen_bodies, lang=lang, min_distance=0.03)
                        if novel or not seen_bodies:
                            deduped.append((s_name, c_body))
                            seen_bodies.append(c_body)
                    candidates = deduped
                except Exception:
                    pass

            passed_prm, pruned_prm = self.mcts.rank_and_prune(
                original_code,
                candidates,
                lang=lang,
                helper_sources=pure_inline_bundle,
                trajectory_memory=self.trajectory_memory,
            )
            self.stats["prm_pruned"] += len(pruned_prm)

            def _textgrad_repair(bad_code: str, gradient_prompt: str) -> str:
                self.stats["mcts_repairs"] += 1
                mid = str(self.profile.get("model_id", "")).lower()
                hint = "\n/no_think" if (is_compact_model and "qwen3" in mid) else ""
                rp_sys = (
                    f"Você é o AetherMind TextGrad Repair Engine ({fence.upper()}). "
                    f"Corrija o código abaixo retornando APENAS o bloco ```{fence} ... ```."
                )
                rp_usr = (
                    f"{gradient_prompt}\n\n"
                    f"Código com falha:\n```{fence}\n{bad_code}\n```\n\n"
                    f"<COGNITIVE_SCAFFOLD>\n{cognitive_scaffold}\n</COGNITIVE_SCAFFOLD>{hint}"
                )
                fixed = self._call_aethermind_llm(rp_sys, rp_usr, 0.25)
                if not fixed:
                    return ""
                return stitch_slice(sl, fixed) if sliced else fixed

            def _crossover_elites(code_a: str, code_b: str, crossover_prompt: str) -> str:
                self.stats["crossovers_done"] += 1
                mid = str(self.profile.get("model_id", "")).lower()
                hint = "\n/no_think" if (is_compact_model and "qwen3" in mid) else ""
                cx_sys = (
                    f"Você é o AetherMind MAP-Elites Crossover Engine ({fence.upper()}). "
                    f"Combine os dois elites retornando APENAS o bloco ```{fence} ... ```."
                )
                cx_usr = (
                    f"{crossover_prompt}\n\n"
                    f"<COGNITIVE_SCAFFOLD>\n{cognitive_scaffold}\n</COGNITIVE_SCAFFOLD>{hint}"
                )
                child = self._call_aethermind_llm(cx_sys, cx_usr, 0.35)
                if not child:
                    return ""
                return stitch_slice(sl, child) if sliced else child

            def _hw_telemetry_hint(base_src: str, cand_src: str) -> str:
                if lang not in ("python", "python3"):
                    return ""
                fn_t = expected_func or "run_benchmark"
                diff = HWTelemetry.compare_python_hw(base_src, cand_src, func_name=fn_t, reps=1, timeout_s=4.0)
                return HWTelemetry.format_textgrad_hint(diff)

            gens = mcts_generations if mcts_generations is not None else (1 if is_compact_model else 2)
            rep_lim = max_repairs_override if max_repairs_override is not None else (1 if is_compact_model else 3)

            # Busca/poda PRM Híbrido + Z3 BMC/Universal + MAP-Elites Multi-Geração + Crossover + HW TextGrad
            ranked = self.mcts.search_with_repair(
                original_code,
                candidates,
                repair_fn=_textgrad_repair,
                lang=lang,
                max_repairs=rep_lim,
                max_depth=2 if is_compact_model else 3,
                run_formal=(lang == "python"),
                generations=gens,
                crossover_fn=_crossover_elites if gens > 1 else None,
                helper_sources=pure_inline_bundle,
                trajectory_memory=self.trajectory_memory,
                hw_telemetry_fn=_hw_telemetry_hint if lang in ("python", "python3") else None,
            )
            if ranked:
                return ranked

        return candidates


UniversalProposerAgent = AetherMindProposerAgent
