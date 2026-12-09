#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Extrator & Reconstrução Universal de Blocos Quentes (EVOLVE-BLOCK + AST/Brace Slicer).

Objetivo: permitir que QUALQUER LLM (de modelos compactos 0.6B/1.5B com n_ctx=2048
até modelos de 7B/70B/cloud) otimize arquivos longos ou com extensos cabeçalhos/bibliotecas
sem estourar contexto e sem risco de corromper trechos imutáveis.
"""

import ast
import re
from dataclasses import dataclass
from typing import Optional, Tuple


_EVOLVE_START = re.compile(r"^[ \t]*(?:#|//)\s*EVOLVE-BLOCK-START[^\n]*\n?", re.MULTILINE)
_EVOLVE_END = re.compile(r"^[ \t]*(?:#|//)\s*EVOLVE-BLOCK-END[^\n]*\n?", re.MULTILINE)


@dataclass
class CodeSlice:
    prefix: str
    hot_block: str
    suffix: str
    context_hint: str
    mode: str  # "full" | "evolve_block" | "function"


def _strip_c_noise_positions(code: str) -> str:
    """Substitui comentários e literais por espaços mantendo índices 1:1 com `code`."""
    out = list(code)
    n = len(code)
    i = 0
    while i < n:
        ch = code[i]
        # Comentário de linha //
        if ch == "/" and i + 1 < n and code[i + 1] == "/":
            while i < n and code[i] != "\n":
                out[i] = " "
                i += 1
            continue
        # Comentário de bloco /* ... */
        if ch == "/" and i + 1 < n and code[i + 1] == "*":
            out[i] = " "
            out[i + 1] = " "
            i += 2
            while i + 1 < n and not (code[i] == "*" and code[i + 1] == "/"):
                if out[i] != "\n":
                    out[i] = " "
                i += 1
            if i + 1 < n:
                out[i] = " "
                out[i + 1] = " "
                i += 2
            else:
                i = n
            continue
        # String "..." ou char '...'
        if ch in ('"', "'"):
            quote = ch
            out[i] = " "
            i += 1
            while i < n:
                c = code[i]
                if out[i] != "\n":
                    out[i] = " "
                if c == "\\" and i + 1 < n:
                    i += 1
                    if out[i] != "\n":
                        out[i] = " "
                    i += 1
                    continue
                if c == quote:
                    i += 1
                    break
                i += 1
            continue
        i += 1
    return "".join(out)


def _find_matching_brace(masked: str, open_idx: int) -> Optional[int]:
    depth = 0
    for i in range(open_idx, len(masked)):
        if masked[i] == "{":
            depth += 1
        elif masked[i] == "}":
            depth -= 1
            if depth == 0:
                return i
    return None


def _summarize_prefix(prefix: str, lang: str) -> str:
    """Extrai últimas declarações úteis do prefixo (usings/globais/assinaturas), ignorando comentários."""
    lines = [
        ln for ln in prefix.splitlines()
        if ln.strip() and not ln.strip().startswith(("//", "#", "/*", "*"))
    ]
    tail = lines[-12:] if len(lines) > 12 else lines
    kept: list[str] = []
    total = 0
    for ln in reversed(tail):
        if len(ln) > 300:
            continue
        if total + len(ln) > 600:
            break
        kept.append(ln)
        total += len(ln) + 1
    return "\n".join(reversed(kept))


def extract_hot_slice(
    code: str,
    lang: str = "python",
    max_chars: int = 2400,
    extra_context: str = "",
) -> CodeSlice:
    """Extrai o trecho mutável (EVOLVE-BLOCK ou função principal/hot) quando o arquivo é longo."""
    def _merge_ctx(base_ctx: str) -> str:
        parts = [p for p in (extra_context.strip(), base_ctx.strip()) if p]
        return "\n\n".join(parts)

    # 1. Marcadores explícitos EVOLVE-BLOCK
    ms = _EVOLVE_START.search(code)
    if ms:
        me = _EVOLVE_END.search(code, ms.end())
        if me:
            prefix = code[:ms.end()]
            hot = code[ms.end():me.start()]
            suffix = code[me.start():]
            return CodeSlice(
                prefix=prefix,
                hot_block=hot,
                suffix=suffix,
                context_hint=_merge_ctx(_summarize_prefix(prefix, lang)),
                mode="evolve_block",
            )

    if len(code) <= max_chars:
        return CodeSlice(prefix="", hot_block=code, suffix="", context_hint=_merge_ctx(""), mode="full")

    l = (lang or "python").lower()
    # 2. Fatiamento automático para C/C++/Rust (prioriza main() ou solve())
    if l in ("c", "cpp", "rust"):
        masked = _strip_c_noise_positions(code)
        target_re = (
            re.compile(r"\bfn\s+main\s*\([^)]*\)\s*\{")
            if l == "rust"
            else re.compile(r"\b(?:int|signed|void)\s+(?:main|solve)\s*\([^)]*\)\s*\{")
        )
        matches = list(target_re.finditer(masked))
        if matches:
            m = matches[-1]
            brace_open = code.find("{", m.start(), m.end() + 1)
            if brace_open >= 0:
                brace_close = _find_matching_brace(masked, brace_open)
                if brace_close is not None and brace_close > brace_open:
                    func_code = code[m.start():brace_close + 1]
                    if 40 <= len(func_code) <= len(code) - 200:
                        prefix = code[:m.start()]
                        suffix = code[brace_close + 1:]
                        return CodeSlice(
                            prefix=prefix,
                            hot_block=func_code,
                            suffix=suffix,
                            context_hint=_merge_ctx(_summarize_prefix(prefix, l)),
                            mode="function",
                        )

    # 3. Fatiamento automático via AST para Python (prioriza run_benchmark / solve / maior def)
    if l in ("python", "python3"):
        try:
            tree = ast.parse(code)
            defs = [n for n in tree.body if isinstance(n, ast.FunctionDef) and hasattr(n, "end_lineno")]
            if defs:
                chosen = None
                for preferred in ("run_benchmark", "solve"):
                    for d in defs:
                        if d.name == preferred:
                            chosen = d
                            break
                    if chosen:
                        break
                if chosen is None:
                    chosen = max(defs, key=lambda d: (d.end_lineno - d.lineno))
                lines = code.splitlines(keepends=True)
                start_idx = chosen.lineno - 1
                end_idx = chosen.end_lineno
                func_code = "".join(lines[start_idx:end_idx])
                if len(func_code) < len(code) - 100:
                    prefix = "".join(lines[:start_idx])
                    suffix = "".join(lines[end_idx:])
                    return CodeSlice(
                        prefix=prefix,
                        hot_block=func_code,
                        suffix=suffix,
                        context_hint=_merge_ctx(_summarize_prefix(prefix, l)),
                        mode="function",
                    )
        except SyntaxError:
            pass

    return CodeSlice(prefix="", hot_block=code, suffix="", context_hint=_merge_ctx(""), mode="full")


def stitch_slice(sl: CodeSlice, candidate_block: str) -> str:
    """Recompõe o bloco otimizado pelo LLM com o prefixo e sufixo originais imutáveis."""
    if sl.mode == "full" or not candidate_block:
        return candidate_block

    cand = candidate_block.strip()
    # Se o LLM devolveu o arquivo completo (comprimento compatível com prefixo + bloco), evita duplicar prefixo
    if sl.mode == "function" and sl.prefix.strip():
        first_line = sl.prefix.strip().splitlines()[0].strip()
        if (
            first_line
            and first_line in cand
            and len(cand) >= len(sl.prefix) + int(len(sl.hot_block) * 0.5)
        ):
            return cand
        # Se o LLM adicionou #include no topo da função fatiada, remove apenas #include já presentes no prefixo
        cand_lines = cand.splitlines()
        cleaned_lines = []
        for ln in cand_lines:
            s_ln = ln.strip()
            if s_ln.startswith("#include") and s_ln in sl.prefix:
                continue
            cleaned_lines.append(ln)
        cand = "\n".join(cleaned_lines).strip()

    if sl.mode == "evolve_block":
        # Remove marcadores duplicados caso o LLM os tenha ecoado dentro da resposta
        cand = _EVOLVE_START.sub("", cand)
        cand = _EVOLVE_END.sub("", cand).strip()
        return sl.prefix + cand + "\n" + sl.suffix

    res = sl.prefix + cand + ("\n" if not cand.endswith("\n") and sl.suffix else "") + sl.suffix
    # Auto-Header Linker para C++: se o bloco fatiado usou containers std:: cujo header não estava no prefixo
    for sym, hdr in (
        ("std::vector", "<vector>"),
        ("vector<", "<vector>"),
        ("std::sort", "<algorithm>"),
        ("std::sqrt", "<cmath>"),
        ("std::unordered_map", "<unordered_map>"),
    ):
        if sym in cand and hdr not in res:
            res = f"#include {hdr}\n" + res
    return res
