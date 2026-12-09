#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Utilitários determinísticos para Skill Files que reescrevem C (apenas stdlib).

Não é um parser C completo: é um scanner de chaves com reconhecimento de assinatura,
suficiente para escopar uma transformação dentro de UMA função sem tocar no resto do
arquivo. Limitação conhecida: chaves dentro de strings ou comentários podem confundir
o casamento — por isso todo skill passa pelo juiz nativo antes de entrar na biblioteca.
"""

import re

_KEYWORDS = {"if", "for", "while", "switch", "return", "sizeof", "do", "else"}

_SIGNATURE = re.compile(r"(?m)^[A-Za-z_][\w \t\*]*?\b(\w+)\s*\(([^;{)]*)\)\s*\{")


def find_functions(src: str) -> dict:
    """Retorna {nome: (inicio, inicio_corpo, fim_corpo)} das funções de topo."""
    funcs = {}
    for m in _SIGNATURE.finditer(src):
        name = m.group(1)
        if name in _KEYWORDS:
            continue
        start = m.start()
        brace = src.find("{", m.end() - 1)
        if brace < 0:
            continue
        depth = 0
        for j in range(brace, len(src)):
            ch = src[j]
            if ch == "{":
                depth += 1
            elif ch == "}":
                depth -= 1
                if depth == 0:
                    funcs[name] = (start, brace, j + 1)
                    break
    return funcs


def apply_in_function(src: str, name: str, fn) -> str:
    """Aplica fn(texto_da_funcao) -> texto_novo apenas no escopo da função."""
    span = find_functions(src).get(name)
    if not span:
        return src
    start, _, end = span
    return src[:start] + fn(src[start:end]) + src[end:]


def replace_in_function(src: str, name: str, old: str, new: str, count: int = 1) -> str:
    """Substituição textual escopada — não vaza para outras funções do arquivo."""

    def transform(body: str) -> str:
        return body.replace(old, new, count) if old in body else body

    return apply_in_function(src, name, transform)


def add_qualifier_to_params(src: str, name: str, qualifier: str = "__restrict") -> str:
    """Insere um qualificador (ex.: __restrict) antes de cada parâmetro de ponteiro."""
    span = find_functions(src).get(name)
    if not span:
        return src
    start, body_start, end = span
    header = src[start:body_start]

    def qualify(m):
        return f"{m.group(1)}{m.group(2)} {qualifier} {m.group(3)}"

    new_header = re.sub(
        r"((?:const\s+)?[A-Za-z_]\w*)\s*(\*+)\s*(\w+)(?=\s*[,)])", qualify, header
    )
    return src[:start] + new_header + src[body_start:end] + src[end:]


def strip_comments(src: str) -> str:
    """Remove comentários // e /* */ para estabilizar casamentos por regex."""
    src = re.sub(r"/\*.*?\*/", "", src, flags=re.DOTALL)
    return re.sub(r"//[^\n]*", "", src)
