#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Fase D / v2: Memória Episódica Bidirecional de Trajetórias (`TrajectoryMemory`).

Indexa tanto vitórias (`outcome="win"`) quanto anti-padrões / falhas reais (`outcome="fail"`)
capturadas pelo Z3 BMC, PropertyFuzzer ou Juiz A-B-B-A:
  - Emite `<TRAJECTORY_PRIORS>` (estratégias vencedoras) e `<ANTI_PATTERNS>` (armadilhas a evitar).
  - Fornece `compute_strategy_prior()` (estimativa bayesiana laplaciana em `[-0.12, +0.12]`)
    para o **PRM Híbrido** em `symbolic_mcts.py`.
100% stdlib.
"""

from collections import defaultdict
import hashlib
import json
import os
import threading
import time
from typing import Any, Dict, List, Optional, Set, Tuple


def _canonical_leaf_hash(record: Dict[str, Any]) -> str:
    clean = {k: v for k, v in record.items() if k != "merkle_leaf_hash"}
    raw = json.dumps(clean, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def _merkle_pair_hash(left_hex: str, right_hex: str) -> str:
    return hashlib.sha256((left_hex + ":" + right_hex).encode("ascii")).hexdigest()


def compute_merkle_root(leaf_hashes: List[str]) -> str:
    if not leaf_hashes:
        return hashlib.sha256(b"EMPTY_MERKLE_TRAJECTORY_STORE").hexdigest()
    level = list(leaf_hashes)
    while len(level) > 1:
        nxt: List[str] = []
        for i in range(0, len(level), 2):
            l = level[i]
            r = level[i + 1] if i + 1 < len(level) else l
            nxt.append(_merkle_pair_hash(l, r))
        level = nxt
    return level[0]


class TrajectoryMemory:
    """
    Armazena e recupera trajetórias positivas e anti-padrões negativos por assinatura semântica,
    com índice invertido O(1), lock reentrante, persistência atômica e Merkle Tree criptográfica (GAP-09).
    """

    def __init__(self, storage_dir: str, filename: str = "_trajectory_memory.json"):
        self.storage_dir = storage_dir
        os.makedirs(self.storage_dir, exist_ok=True)
        self.path = os.path.join(self.storage_dir, filename)
        base_stem = os.path.splitext(self.path)[0]
        self.merkle_path = f"{base_stem}.merkle.json"
        self._lock = threading.RLock()
        self._stored_merkle_root: Optional[str] = None
        self.records: List[Dict[str, Any]] = self._load()
        self._by_sig: Dict[Tuple[str, str], Set[int]] = defaultdict(set)
        self._by_tag: Dict[Tuple[str, str], Set[int]] = defaultdict(set)
        self._rebuild_index()

    def _load(self) -> List[Dict[str, Any]]:
        if os.path.exists(self.merkle_path):
            try:
                with open(self.merkle_path, "r", encoding="utf-8") as mf:
                    mdata = json.load(mf)
                if isinstance(mdata, dict):
                    self._stored_merkle_root = mdata.get("merkle_root")
            except Exception:
                pass
        if not os.path.exists(self.path):
            return []
        try:
            with open(self.path, "r", encoding="utf-8") as f:
                data = json.load(f)
            if isinstance(data, list):
                return data
            if isinstance(data, dict) and isinstance(data.get("records"), list):
                self._stored_merkle_root = self._stored_merkle_root or data.get("merkle_root")
                return data["records"]
            return []
        except Exception:
            return []

    def _rebuild_index(self) -> None:
        self._by_sig.clear()
        self._by_tag.clear()
        for idx, rec in enumerate(self.records):
            l = str(rec.get("lang") or "python").lower()
            sig = str(rec.get("signature_key") or "")
            if sig:
                self._by_sig[(l, sig)].add(idx)
            for t in (rec.get("tags") or []):
                self._by_tag[(l, str(t))].add(idx)
            if "merkle_leaf_hash" not in rec:
                rec["merkle_leaf_hash"] = _canonical_leaf_hash(rec)

    def merkle_root(self) -> str:
        with self._lock:
            leaves = [rec.get("merkle_leaf_hash") or _canonical_leaf_hash(rec) for rec in self.records]
            return compute_merkle_root(leaves)

    def get_merkle_proof(self, index: int) -> List[Dict[str, str]]:
        with self._lock:
            if index < 0 or index >= len(self.records):
                raise IndexError(f"Record index out of range: {index}")
            level = [rec.get("merkle_leaf_hash") or _canonical_leaf_hash(rec) for rec in self.records]
            proof: List[Dict[str, str]] = []
            idx = index
            while len(level) > 1:
                if idx % 2 == 0:
                    sib_idx = idx + 1 if idx + 1 < len(level) else idx
                    proof.append({"position": "right", "hash": level[sib_idx]})
                else:
                    proof.append({"position": "left", "hash": level[idx - 1]})
                nxt: List[str] = []
                for i in range(0, len(level), 2):
                    l = level[i]
                    r = level[i + 1] if i + 1 < len(level) else l
                    nxt.append(_merkle_pair_hash(l, r))
                level = nxt
                idx //= 2
            return proof

    @staticmethod
    def verify_merkle_proof(record: Dict[str, Any], proof: List[Dict[str, str]], root: str) -> bool:
        cur = _canonical_leaf_hash(record)
        for step in proof:
            if step.get("position") == "left":
                cur = _merkle_pair_hash(step["hash"], cur)
            else:
                cur = _merkle_pair_hash(cur, step["hash"])
        return cur == root

    def verify_store_integrity(self) -> Dict[str, Any]:
        with self._lock:
            leaf_mismatches = 0
            for rec in self.records:
                expected_leaf = _canonical_leaf_hash(rec)
                if rec.get("merkle_leaf_hash") != expected_leaf:
                    leaf_mismatches += 1
            computed_root = self.merkle_root()
            root_matches = (self._stored_merkle_root is None) or (self._stored_merkle_root == computed_root)
            return {
                "ok": (leaf_mismatches == 0 and root_matches),
                "record_count": len(self.records),
                "leaf_mismatches": leaf_mismatches,
                "root_matches": root_matches,
                "merkle_root": computed_root,
            }

    def _save(self) -> None:
        with self._lock:
            trimmed = self.records[-400:]
            if len(trimmed) != len(self.records):
                self.records = trimmed
                self._rebuild_index()
            root = self.merkle_root()
            self._stored_merkle_root = root
            tmp_path = f"{self.path}.{os.getpid()}.{threading.get_ident()}.tmp"
            merkle_tmp = f"{self.merkle_path}.{os.getpid()}.{threading.get_ident()}.tmp"
            merkle_payload = {
                "schema": "merkle_trajectory_store_v1",
                "merkle_root": root,
                "record_count": len(self.records),
                "leaf_hashes": [rec.get("merkle_leaf_hash") or _canonical_leaf_hash(rec) for rec in self.records],
            }
            try:
                # Keep _trajectory_memory.json as canonical JSON list for backward-compatible consumers (LEAP, DPO)
                with open(tmp_path, "w", encoding="utf-8") as f:
                    json.dump(self.records, f, indent=2, ensure_ascii=False)
                os.replace(tmp_path, self.path)
                with open(merkle_tmp, "w", encoding="utf-8") as mf:
                    json.dump(merkle_payload, mf, indent=2, ensure_ascii=False)
                os.replace(merkle_tmp, self.merkle_path)
            except Exception:
                for p in (tmp_path, merkle_tmp):
                    try:
                        if os.path.exists(p):
                            os.remove(p)
                    except Exception:
                        pass

    def record_trajectory(
        self,
        lang: str,
        signature_key: str,
        bottleneck_tags: List[str],
        strategy: str,
        repair_hint: str,
        speedup: float,
        error_pattern: str = "",
    ) -> None:
        if speedup < 1.15:
            return
        entry = {
            "outcome": "win",
            "lang": (lang or "python").lower(),
            "signature_key": signature_key,
            "tags": list(dict.fromkeys(bottleneck_tags)),
            "strategy": strategy[:120],
            "repair_hint": repair_hint[:320],
            "error_pattern": error_pattern[:160],
            "speedup": round(float(speedup), 4),
            "ts": int(time.time()),
        }
        entry["merkle_leaf_hash"] = _canonical_leaf_hash(entry)
        with self._lock:
            for idx, cur in enumerate(self.records):
                if (
                    cur.get("outcome", "win") == "win"
                    and cur.get("signature_key") == signature_key
                    and cur.get("lang") == entry["lang"]
                    and cur.get("strategy") == entry["strategy"]
                ):
                    if float(entry["speedup"]) >= float(cur.get("speedup", 1.0)):
                        self.records[idx] = entry
                        self._save()
                    return
            self.records.append(entry)
            new_idx = len(self.records) - 1
            self._by_sig[(entry["lang"], signature_key)].add(new_idx)
            for t in entry["tags"]:
                self._by_tag[(entry["lang"], str(t))].add(new_idx)
            self._save()

    def record_unmeasured(
        self,
        lang: str,
        signature_key: str,
        bottleneck_tags: List[str],
        strategy: str,
        error_pattern: str,
    ) -> None:
        """
        INVARIANTE I-NULL / I-NAO-DECAI: registra erro de instrumento/infra
        (`score=None`, `observed=False`) sem jamais contaminar `compute_strategy_prior()`.
        """
        entry = {
            "outcome": "unmeasured",
            "observed": False,
            "score": None,
            "speedup": None,
            "lang": (lang or "python").lower(),
            "signature_key": signature_key,
            "tags": list(dict.fromkeys(bottleneck_tags)),
            "strategy": strategy[:120],
            "error_pattern": (error_pattern or "NAO_MEDIDO")[:220],
            "ts": int(time.time()),
        }
        entry["merkle_leaf_hash"] = _canonical_leaf_hash(entry)
        with self._lock:
            self.records.append(entry)
            new_idx = len(self.records) - 1
            self._by_sig[(entry["lang"], signature_key)].add(new_idx)
            for t in entry["tags"]:
                self._by_tag[(entry["lang"], str(t))].add(new_idx)
            self._save()

    def record_failure(
        self,
        lang: str,
        signature_key: str,
        bottleneck_tags: List[str],
        strategy: str,
        error_pattern: str,
        counterexample: Optional[Dict[str, Any]] = None,
        observed: bool = True,
    ) -> None:
        """Grava anti-padrão negativo observado (falha formal Z3/Fuzzer ou rejeição no Juiz A-B-B-A)."""
        if not observed:
            self.record_unmeasured(lang, signature_key, bottleneck_tags, strategy, error_pattern)
            return
        entry = {
            "outcome": "fail",
            "observed": True,
            "lang": (lang or "python").lower(),
            "signature_key": signature_key,
            "tags": list(dict.fromkeys(bottleneck_tags)),
            "strategy": strategy[:120],
            "error_pattern": (error_pattern or "falha desconhecida")[:220],
            "counterexample": counterexample,
            "speedup": 0.0,
            "ts": int(time.time()),
        }
        entry["merkle_leaf_hash"] = _canonical_leaf_hash(entry)
        with self._lock:
            # Evita duplicar exatamente o mesmo anti-padrão na mesma assinatura/estratégia
            for idx, cur in enumerate(self.records):
                if (
                    cur.get("outcome") == "fail"
                    and cur.get("signature_key") == signature_key
                    and cur.get("lang") == entry["lang"]
                    and cur.get("strategy") == entry["strategy"]
                    and cur.get("error_pattern") == entry["error_pattern"]
                ):
                    self.records[idx]["ts"] = entry["ts"]
                    self.records[idx]["merkle_leaf_hash"] = _canonical_leaf_hash(self.records[idx])
                    self._save()
                    return
            self.records.append(entry)
            new_idx = len(self.records) - 1
            self._by_sig[(entry["lang"], signature_key)].add(new_idx)
            for t in entry["tags"]:
                self._by_tag[(entry["lang"], str(t))].add(new_idx)
            self._save()

    def _candidate_indices(self, lang_norm: str, signature_key: str, bottleneck_tags: List[str]) -> List[int]:
        cands: Set[int] = set(self._by_sig.get((lang_norm, signature_key), ()))
        for t in bottleneck_tags:
            cands.update(self._by_tag.get((lang_norm, str(t)), ()))
        return sorted(i for i in cands if i < len(self.records))

    def compute_strategy_prior(
        self,
        lang: str,
        signature_key: str,
        bottleneck_tags: List[str],
        strategy: str,
    ) -> float:
        """
        Retorna ajuste bayesiano laplaciano em `[-0.12, +0.12]` para o PRM Híbrido
        com base no histórico real de vitórias vs falhas dessa estratégia/assinatura (O(1) via índice invertido).
        """
        l = (lang or "python").lower()
        q_tags = set(bottleneck_tags)
        strat_norm = (strategy or "")[:60].lower()
        wins = 0.0
        fails = 0.0
        with self._lock:
            for idx in self._candidate_indices(l, signature_key, bottleneck_tags):
                rec = self.records[idx]
                if rec.get("lang") != l:
                    continue
                if rec.get("outcome") == "unmeasured" or rec.get("observed") is False:
                    continue
                r_tags = set(rec.get("tags") or [])
                exact_sig = rec.get("signature_key") == signature_key
                tag_overlap = len(q_tags & r_tags)
                if not exact_sig and tag_overlap == 0:
                    continue
                r_strat = str(rec.get("strategy") or "")[:60].lower()
                strat_match = bool(strat_norm and (strat_norm in r_strat or r_strat in strat_norm))
                weight = (2.0 if exact_sig else 0.5 * tag_overlap) * (2.0 if strat_match else 0.4)
                if rec.get("outcome", "win") == "win":
                    wins += weight
                else:
                    fails += weight
        if wins == 0.0 and fails == 0.0:
            return 0.0
        # Suavização de Laplace centrada em 0.5
        posterior = (wins + 1.0) / (wins + fails + 2.0)
        return round(max(-0.12, min(0.12, (posterior - 0.5) * 0.24)), 4)

    def query_priors(
        self,
        lang: str,
        signature_key: str,
        bottleneck_tags: List[str],
        top_k: int = 2,
    ) -> List[Dict[str, Any]]:
        l = (lang or "python").lower()
        q_tags = set(bottleneck_tags)
        scored = []
        with self._lock:
            for idx in self._candidate_indices(l, signature_key, bottleneck_tags):
                rec = self.records[idx]
                if rec.get("lang") != l or rec.get("outcome", "win") != "win" or rec.get("observed") is False:
                    continue
                r_tags = set(rec.get("tags") or [])
                exact_bonus = 3.0 if rec.get("signature_key") == signature_key else 0.0
                overlap = len(q_tags & r_tags)
                if exact_bonus == 0.0 and overlap == 0:
                    continue
                sp_bonus = min(2.0, float(rec.get("speedup", 1.0)) / 50.0)
                scored.append((exact_bonus + overlap * 1.5 + sp_bonus, rec))
        scored.sort(key=lambda x: x[0], reverse=True)
        return [r for _, r in scored[:top_k]]

    def query_anti_patterns(
        self,
        lang: str,
        signature_key: str,
        bottleneck_tags: List[str],
        top_k: int = 2,
    ) -> List[Dict[str, Any]]:
        l = (lang or "python").lower()
        q_tags = set(bottleneck_tags)
        scored = []
        with self._lock:
            for idx in self._candidate_indices(l, signature_key, bottleneck_tags):
                rec = self.records[idx]
                if rec.get("lang") != l or rec.get("outcome") != "fail" or rec.get("observed") is False:
                    continue
                r_tags = set(rec.get("tags") or [])
                exact_bonus = 3.0 if rec.get("signature_key") == signature_key else 0.0
                overlap = len(q_tags & r_tags)
                if exact_bonus == 0.0 and overlap == 0:
                    continue
                scored.append((exact_bonus + overlap * 1.2, rec))
        scored.sort(key=lambda x: x[0], reverse=True)
        return [r for _, r in scored[:top_k]]

    def format_priors_prompt(
        self,
        lang: str,
        signature_key: str,
        bottleneck_tags: List[str],
        top_k: int = 2,
    ) -> str:
        blocks: List[str] = []
        priors = self.query_priors(lang, signature_key, bottleneck_tags, top_k=top_k)
        if priors:
            lines = [
                f"- Padrão similar ({p.get('signature_key')}, {p.get('speedup')}x): "
                f"{p.get('repair_hint') or p.get('strategy')}"
                for p in priors
            ]
            blocks.append("<TRAJECTORY_PRIORS>\n" + "\n".join(lines) + "\n</TRAJECTORY_PRIORS>")

        antis = self.query_anti_patterns(lang, signature_key, bottleneck_tags, top_k=top_k)
        if antis:
            alines = []
            for a in antis:
                cex = f" | cex={a['counterexample']}" if a.get("counterexample") else ""
                alines.append(f"- EVITE ({a.get('strategy')}): {a.get('error_pattern')}{cex}")
            blocks.append("<ANTI_PATTERNS>\n" + "\n".join(alines) + "\n</ANTI_PATTERNS>")

        return ("\n".join(blocks) + "\n\n") if blocks else ""
