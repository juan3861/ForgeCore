#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Registro de efetividade da biblioteca de skills.

O problema que isto resolve: a biblioteca cresce para sempre e a ordem de varredura era
"mais recente primeiro". Um skill novo (não testado) passava na frente de um skill que
já ganhou dez vezes — e, como o Estágio 1 tenta a cadeia até o juiz aprovar, cada skill
ruim no topo custa um ciclo completo de medição.

Aqui cada skill acumula (casou, ganhou, perdeu). A ordem passa a ser por histórico, com
suavização de Laplace para que um skill novo não seja nem primeiro nem último por
acaso, e um skill que perde sempre desce sozinho.

Nada é apagado: aposentadoria é `os.replace` para `.retired`, reversível.
"""

import json
import os
import time
from typing import Dict, List, Optional


class SkillLedger:
    FILENAME = "_ledger.json"

    def __init__(self, skills_dir: str = "./skills", min_losses_to_retire: int = 5):
        self.dir = skills_dir
        self.min_losses = int(min_losses_to_retire)
        self._cache: Optional[Dict] = None

    # -- persistência ------------------------------------------------------
    def _path(self) -> str:
        return os.path.join(self.dir, self.FILENAME)

    def load(self) -> Dict:
        if self._cache is not None:
            return self._cache
        try:
            with open(self._path(), "r", encoding="utf-8") as f:
                data = json.load(f)
            if not isinstance(data, dict):
                data = {}
        except (OSError, ValueError):
            data = {}
        self._cache = data
        return data

    def save(self) -> None:
        if self._cache is None:
            return
        # Escrita direta, não tmp+replace: `os.replace` neste host já custou 4,4s numa
        # chamada (camada de segurança). Telemetria truncada é recuperável; varredura
        # lenta não. Ver skill_index.save().
        try:
            os.makedirs(self.dir, exist_ok=True)
            with open(self._path(), "w", encoding="utf-8") as f:
                json.dump(self._cache, f, indent=2, sort_keys=True)
        except OSError:
            pass  # o registro é telemetria: falhar em gravar não pode derrubar a rodada

    # -- escrita -----------------------------------------------------------
    @staticmethod
    def _bump(data: Dict, name: str, won: bool) -> None:
        e = data.get(name) or {"matched": 0, "won": 0, "lost": 0, "last_used": 0}
        e["matched"] = int(e.get("matched", 0)) + 1
        if won:
            e["won"] = int(e.get("won", 0)) + 1
        else:
            e["lost"] = int(e.get("lost", 0)) + 1
        e["last_used"] = int(time.time())
        data[name] = e

    def record(self, name: str, won: bool) -> None:
        data = self.load()
        self._bump(data, name, won)
        self.save()

    def record_label(self, label: str, won: bool) -> None:
        """Registra um rótulo composto (`a.py+b.py`) nos dois componentes.

        # NOVO: com composição, o vencedor pode ser um par. Atribuir a vitória só ao
        # primeiro nome daria histórico errado ao segundo e o faria ser aposentado por
        # derrota que ele não teve.
        """
        nomes = [n.strip() for n in str(label).split("+") if n.strip()]
        if not nomes:
            return
        data = self.load()
        for n in nomes:
            self._bump(data, n, won)
        self.save()

    # -- leitura -----------------------------------------------------------
    def score(self, name: str) -> float:
        """Taxa de vitória com suavização de Laplace.

        Sem histórico = 0.5 (nem primeiro, nem último). Com 10 vitórias = 0.92.
        Com 0 vitórias e 5 derrotas = 0.14.

        Rótulo composto (`a.py+b.py`) é a média dos componentes: um par só é tão bom
        quanto a pior metade dele.
        """
        if "+" in str(name):
            partes = [p.strip() for p in str(name).split("+") if p.strip()]
            if not partes:
                return 0.5
            return sum(self.score(p) for p in partes) / len(partes)
        e = self.load().get(name) or {}
        won = int(e.get("won", 0))
        lost = int(e.get("lost", 0))
        return (won + 1.0) / (won + lost + 2.0)

    def rank(self, entries: List[tuple]) -> List[tuple]:
        """Reordena [(nome, código)] por histórico; empate desfeito por recência.

        `entries` chega na ordem de mtime desc (mais recente primeiro), que é o
        desempate natural para skills sem histórico.
        """
        idx = {name: i for i, (name, _) in enumerate(entries)}
        return sorted(entries, key=lambda e: (-self.score(e[0]), idx[e[0]]))

    def should_retire(self, name: str) -> bool:
        e = self.load().get(name) or {}
        won = int(e.get("won", 0))
        lost = int(e.get("lost", 0))
        return won == 0 and lost >= self.min_losses

    def retire(self, name: str) -> Optional[str]:
        """Move o skill para `.retired`. Reversível; nunca apaga."""
        src = os.path.join(self.dir, name)
        if not os.path.exists(src):
            return None
        dst = src + ".retired"
        try:
            os.replace(src, dst)
        except OSError:
            return None
        return dst

    def sweep(self, names: List[str]) -> List[str]:
        retired = []
        for n in names:
            if self.should_retire(n) and self.retire(n):
                retired.append(n)
        return retired

    def summary(self) -> str:
        data = self.load()
        if not data:
            return "registro vazio"
        won = sum(int(e.get("won", 0)) for e in data.values())
        lost = sum(int(e.get("lost", 0)) for e in data.values())
        mortos = sum(1 for n in data if self.should_retire(n))
        return (f"{len(data)} skills | {won} vitórias | {lost} derrotas | "
                f"{mortos} candidatos a aposentadoria")
