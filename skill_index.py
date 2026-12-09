#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Índice persistente da biblioteca de skills.

Medido antes de existir: 300 skills custavam **1,04s de inspeção AST** (3,47ms cada) mais
463ms de import — e a inspeção era refeita do zero a cada processo, porque o cache vivia
só em memória. Com 500 skills a varredura fria chegava a 4,4s, contra a promessa de
milissegundos do Estágio 1.

O índice guarda, por skill, o veredito de segurança e a linguagem alvo, chaveado por
(mtime, tamanho). Num processo novo, um `os.stat` barato substitui o parse da AST — e a
linguagem declarada permite pular o import inteiro de skills que não servem ao alvo.

Segurança: o índice só evita re-inspecionar arquivo que NÃO mudou. mtime ou tamanho
diferente ⇒ inspeção completa de novo. Um arquivo plantado com o mesmo mtime de um
veredito antigo exigiria também o mesmo tamanho e não é o modelo de ameaça aqui (o
atacante com escrita em `skills/` já venceu por outro caminho).
"""

import hashlib
import json
import os
from typing import Dict, Optional


class SkillIndex:
    FILENAME = "_index.json"

    def __init__(self, skills_dir: str):
        self.dir = skills_dir
        self._data: Optional[Dict] = None
        self._dirty = False

    def _path(self) -> str:
        return os.path.join(self.dir, self.FILENAME)

    def _load(self) -> Dict:
        if self._data is None:
            try:
                with open(self._path(), "r", encoding="utf-8") as f:
                    d = json.load(f)
                self._data = d if isinstance(d, dict) else {}
            except (OSError, ValueError):
                self._data = {}
        return self._data

    def entry(self, path: str) -> Optional[Dict]:
        """Entrada válida para a versão atual do arquivo, ou None."""
        try:
            st = os.stat(path)
        except OSError:
            return None
        e = self._load().get(os.path.basename(path))
        if not e:
            return None
        # mtime em ns quando disponível: segundo inteiro é grosseiro demais para
        # arquivos escritos em sequência no mesmo segundo (foi o caso dos testes).
        if int(e.get("mtime_ns", -1)) != int(st.st_mtime_ns) or int(e.get("size", -1)) != st.st_size:
            return None
        return e

    def update(self, path: str, lang: str = None, safe: bool = None, reason: str = "",
               triggers: list = None, when_not: list = None) -> None:
        try:
            st = os.stat(path)
        except OSError:
            return
        d = self._load()
        name = os.path.basename(path)
        old = d.get(name) or {}
        e = dict(old)
        e["mtime_ns"] = int(st.st_mtime_ns)
        e["size"] = int(st.st_size)
        if lang is not None:
            e["lang"] = str(lang)
        if safe is not None:
            e["safe"] = bool(safe)
            e["reason"] = str(reason)[:200]
        if triggers is not None:
            e["triggers"] = [str(t) for t in triggers]
        if when_not is not None:
            e["when_not"] = [str(w) for w in when_not]
        # # FIX (medido): marcar sujo SEMPRE reescrevia o índice inteiro a cada
        # varredura — e cada escrita paga o scan da camada de segurança. Com 500 skills
        # isso custava mais que a inspeção que o índice veio evitar: 2580ms "com índice"
        # contra 730ms "sem índice". Agora só grava quando o conteúdo muda de fato.
        if e != old:
            d[name] = e
            self._dirty = True

    def save(self) -> None:
        if not self._dirty or self._data is None:
            return
        # # NOVO (medido): `os.replace` neste host custa 1-30ms normalmente, mas já foi
        # medido em **4,4s** numa única chamada — a camada de segurança escaneia o
        # rename e o custo não é determinístico. Um índice de telemetria não pode pagar
        # isso por varredura, e não precisa de escrita atômica: se o JSON ficar truncado,
        # `_load` cai no `except ValueError` e reconstrói. Escrita direta.
        try:
            os.makedirs(self.dir, exist_ok=True)
            with open(self._path(), "w", encoding="utf-8") as f:
                json.dump(self._data, f, indent=2, sort_keys=True)
            self._dirty = False
        except OSError:
            pass  # telemetria: falhar em gravar não pode derrubar a varredura

    def prune(self, existing: set) -> int:
        """Remove do índice entradas de arquivos que não existem mais."""
        d = self._load()
        mortos = [k for k in d if k not in existing]
        for k in mortos:
            del d[k]
        if mortos:
            self._dirty = True
        return len(mortos)
