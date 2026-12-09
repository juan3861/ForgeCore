#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
SOTA v4 Frontier 3: Online Contrastive Preference & DPO/GRPO Weight-Improvement Pipeline.

Implementa:
  - `PreferencePair` & `PreferencePairBuilder`: colhe pares reais de preferência
    `(prompt, chosen, rejected, margin, metadata)` a partir de:
      a) `F:\\tools\\forge_core\\.scratch\\_trajectory_memory.json` (vitórias vs anti-padrões),
      b) `F:\\tools\\forge_core\\.scratch\\effibenchx_py3_50_checkpoint.json` e
         `effibenchx_cpp_checkpoint.json` (tarefas resolvidas mais rápido que humanos vs baseline/falhas),
      c) Pares contrafactuais / contraexemplos injetados em tempo real via `add_pair(...)`.
    Exporta JSONL compatível com HuggingFace/TRL (`export_jsonl(out_path)`).
  - `TokenSequencePolicyHead` & `ByteLevelTokenizer`: modelo autoregressivo leve em PyTorch puro
    (sem exigir `peft`/`trl` e com zero downloads externos) + tokenizer UTF-8 byte-level
    (ou tokenizer local `transformers` se fornecido explicitamente sem rede).
  - `PyTorchDPOCalibrator`: executa otimização real com `torch.optim.AdamW` usando a perda
    exata de Direct Preference Optimization (DPO):
      L_DPO = -log sigmoid(beta * ((logp_theta(y_w) - logp_ref(y_w))
                                   - (logp_theta(y_l) - logp_ref(y_l))))
    com cabeçote de política treinável (`policy_head`) e cabeçote de referência congelado (`ref_head`).
  - `DPOTrainingReport`: relatório tipado com métricas reais antes/depois e artefatos salvos
    (`.jsonl` e `dpo_policy_head.pt`).
"""

from __future__ import annotations

import copy
import dataclasses
import json
import math
import os
from pathlib import Path
import random
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

import torch
import torch.nn as nn
import torch.nn.functional as F

DEFAULT_SCRATCH_DIR = Path(r"F:\tools\forge_core\.scratch")
DEFAULT_JSONL_PATH = DEFAULT_SCRATCH_DIR / "dpo_preferences_v4.jsonl"
DEFAULT_WEIGHTS_PATH = DEFAULT_SCRATCH_DIR / "dpo_policy_head.pt"


@dataclasses.dataclass
class PreferencePair:
    """Par de preferência contrastiva compatível com DPO/GRPO e exportação HF/TRL."""

    prompt: str
    chosen: str
    rejected: str
    margin: float = 1.0
    metadata: Dict[str, Any] = dataclasses.field(default_factory=dict)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "prompt": self.prompt,
            "chosen": self.chosen,
            "rejected": self.rejected,
            "margin": float(self.margin),
            "metadata": dict(self.metadata),
        }


@dataclasses.dataclass
class DPOTrainingReport:
    """Relatório empírico completo de calibração DPO em PyTorch."""

    pairs_harvested: int
    jsonl_path: str
    steps_run: int
    initial_loss: float
    final_loss: float
    loss_reduction_pct: float
    initial_reward_margin: float
    final_reward_margin: float
    adapter_weights_path: str

    def to_dict(self) -> Dict[str, Any]:
        return dataclasses.asdict(self)


class PreferencePairBuilder:
    """Construtor online de pares de preferência a partir de trajetórias, checkpoints e contraexemplos."""

    def __init__(self, scratch_dir: Optional[str] = None):
        self.scratch_dir = Path(scratch_dir) if scratch_dir else DEFAULT_SCRATCH_DIR
        self.pairs: List[PreferencePair] = []
        self._seen_keys: set[Tuple[str, str, str]] = set()

    def __len__(self) -> int:
        return len(self.pairs)

    def to_dicts(self) -> List[Dict[str, Any]]:
        return [p.to_dict() for p in self.pairs]

    def add_pair(
        self,
        prompt: str,
        chosen: str,
        rejected: str,
        margin: float = 1.0,
        metadata: Optional[Dict[str, Any]] = None,
    ) -> PreferencePair:
        """Adiciona um par contrafactual / contraexemplo diretamente ao dataset."""
        p_clean = str(prompt or "").strip()
        c_clean = str(chosen or "").strip()
        r_clean = str(rejected or "").strip()
        if not p_clean or not c_clean or not r_clean:
            raise ValueError("prompt, chosen e rejected devem ser strings não vazias.")
        if c_clean == r_clean:
            r_clean = r_clean + "\n# [REJECTED: sem ganho ou violação semântica]"

        key = (p_clean, c_clean, r_clean)
        if key in self._seen_keys:
            for existing in self.pairs:
                if (existing.prompt, existing.chosen, existing.rejected) == key:
                    return existing

        pair = PreferencePair(
            prompt=p_clean,
            chosen=c_clean,
            rejected=r_clean,
            margin=max(0.01, float(margin)),
            metadata=dict(metadata or {"source": "live_counterfactual"}),
        )
        self._seen_keys.add(key)
        self.pairs.append(pair)
        return pair

    def harvest_trajectory_memory(self, path: Optional[str] = None) -> int:
        """Colhe pares (win vs fail/anti-pattern) de `_trajectory_memory.json`."""
        tm_path = Path(path) if path else (self.scratch_dir / "_trajectory_memory.json")
        if not tm_path.exists():
            return 0

        try:
            raw = json.loads(tm_path.read_text(encoding="utf-8"))
        except Exception:
            return 0
        if isinstance(raw, dict) and isinstance(raw.get("records"), list):
            raw = raw["records"]
        if not isinstance(raw, list):
            return 0

        wins: List[Dict[str, Any]] = []
        fails: List[Dict[str, Any]] = []
        for rec in raw:
            if not isinstance(rec, dict):
                continue
            outcome = str(rec.get("outcome", "")).lower()
            speedup = float(rec.get("speedup", 0.0) or 0.0)
            if outcome == "fail" or (outcome != "win" and speedup <= 1.0):
                fails.append(rec)
            elif outcome == "win" or speedup > 1.15:
                wins.append(rec)

        added = 0
        for win in wins:
            lang = str(win.get("lang", "python")).lower()
            sig = str(win.get("signature_key", "unknown"))
            tags = win.get("tags") or []
            win_strat = str(win.get("strategy", "")).strip()
            repair_hint = str(win.get("repair_hint", "")).strip()
            win_speedup = float(win.get("speedup", 1.0) or 1.0)

            same_sig_fails = [
                f for f in fails
                if str(f.get("lang", "python")).lower() == lang
                and str(f.get("signature_key", "")) == sig
            ]
            same_lang_fails = [
                f for f in fails if str(f.get("lang", "python")).lower() == lang
            ]
            matched_fails = same_sig_fails or same_lang_fails[:1]

            prompt = (
                f"[{lang}] Otimize função com assinatura `{sig}` "
                f"(tags={','.join(map(str, tags)) if tags else 'none'}) mantendo equivalência formal."
            )
            chosen = (
                f"Estratégia vencedora: {win_strat}\n"
                f"Diagnóstico/Reparo: {repair_hint or win_strat}\n"
                f"Speedup verificado: {win_speedup:.2f}x"
            )

            if matched_fails:
                for fail in matched_fails[:2]:
                    fail_strat = str(fail.get("strategy", "baseline")).strip()
                    err = str(fail.get("error_pattern", "")).strip()
                    cex = fail.get("counterexample")
                    rejected = (
                        f"Anti-padrão rejeitado: {fail_strat}\n"
                        f"Falha/Regressão: {err or 'speedup insuficiente ou falha formal'}\n"
                        f"Contraexemplo: {json.dumps(cex, ensure_ascii=False) if cex else 'none'}"
                    )
                    margin = round(math.log1p(max(0.1, win_speedup)), 4)
                    before = len(self.pairs)
                    self.add_pair(
                        prompt=prompt,
                        chosen=chosen,
                        rejected=rejected,
                        margin=margin,
                        metadata={
                            "source": "trajectory_memory",
                            "lang": lang,
                            "signature_key": sig,
                            "win_speedup": win_speedup,
                            "fail_signature": fail.get("signature_key", sig),
                        },
                    )
                    if len(self.pairs) > before:
                        added += 1
            else:
                rejected = (
                    f"Baseline não otimizado para `{sig}`: mantém loop escalar/recursão ingênua "
                    f"sem aplicar {win_strat or 'redução algorítmica'} (speedup=1.00x)."
                )
                margin = round(math.log1p(max(0.1, win_speedup)), 4)
                before = len(self.pairs)
                self.add_pair(
                    prompt=prompt,
                    chosen=chosen,
                    rejected=rejected,
                    margin=margin,
                    metadata={
                        "source": "trajectory_memory_baseline_pair",
                        "lang": lang,
                        "signature_key": sig,
                        "win_speedup": win_speedup,
                    },
                )
                if len(self.pairs) > before:
                    added += 1

        return added

    def _extract_ebx_code_pair(self, task_id: str, lang: str) -> Tuple[Optional[str], Optional[str]]:
        """Extrai código escolhido vs baseline do diretório `ebx_<id>` se houver variantes distintas."""
        task_dir = self.scratch_dir / f"ebx_{task_id}"
        if not task_dir.is_dir():
            return None, None

        ext = ".cpp" if "cpp" in lang else ".py"
        if ext == ".cpp":
            preferred = sorted(task_dir.glob("src_*.cpp")) + sorted(task_dir.glob("cand_cand*/candidate.cpp"))
            baseline = sorted(task_dir.glob("cand0_0.cpp")) + sorted(task_dir.glob("cand_priv*/candidate.cpp"))
        else:
            preferred = sorted(task_dir.glob("privbest1_*.py")) + sorted(task_dir.glob("cand_cand*/candidate.py"))
            baseline = sorted(task_dir.glob("cand0_0.py")) + sorted(task_dir.glob("privbest0_*.py"))

        def _first_text(paths: List[Path]) -> Optional[str]:
            for p in paths:
                try:
                    txt = p.read_text(encoding="utf-8", errors="ignore").strip()
                    if txt:
                        return txt[:600]
                except OSError:
                    continue
            return None

        chosen_code = _first_text(preferred)
        rejected_code = _first_text(baseline)
        if chosen_code and rejected_code and chosen_code != rejected_code:
            return chosen_code, rejected_code
        return chosen_code, None

    def harvest_effibenchx_checkpoints(
        self,
        paths: Optional[Sequence[str]] = None,
    ) -> int:
        """Colhe pares de preferência de `effibenchx_py3_50_checkpoint.json` e `effibenchx_cpp_checkpoint.json`."""
        ckpt_paths = (
            [Path(p) for p in paths]
            if paths is not None
            else [
                self.scratch_dir / "effibenchx_py3_50_checkpoint.json",
                self.scratch_dir / "effibenchx_cpp_checkpoint.json",
            ]
        )

        added = 0
        for ckpt in ckpt_paths:
            if not ckpt.exists():
                continue
            try:
                data = json.loads(ckpt.read_text(encoding="utf-8"))
            except Exception:
                continue

            summary = data.get("summary", {})
            lang = str(summary.get("lang", "python3")).lower()
            tasks = data.get("tasks", [])
            if not isinstance(tasks, list):
                continue

            slower_or_failed = [
                t for t in tasks
                if isinstance(t, dict)
                and (not t.get("opt1") or (t.get("efficiency_vs_human") is not None and float(t["efficiency_vs_human"]) < 1.0))
            ]

            for idx, task in enumerate(tasks):
                if not isinstance(task, dict):
                    continue
                eff = task.get("efficiency_vs_human")
                if not task.get("opt1") or eff is None or float(eff) <= 1.0:
                    continue

                eff_val = float(eff)
                tid = str(task.get("id", f"task_{idx}"))
                title = str(task.get("title", "Benchmark Task"))
                source = str(task.get("source", "universal_mcts_v2"))
                human_ms = task.get("human_ms")
                best_ms = task.get("best_ms")
                tokens_used = task.get("tokens_used", 0)

                chosen_code, rejected_code = self._extract_ebx_code_pair(tid, lang)

                prompt = (
                    f"[{lang}] EffiBench-X #{tid} ({title}): "
                    f"gere implementação semanticamente equivalente com latência inferior ao baseline humano ({human_ms}ms)."
                )
                chosen = (
                    f"[ACCEPTED source={source} opt1=True eff={eff_val:.3f}x best_ms={best_ms} human_ms={human_ms} tokens={tokens_used}]\n"
                    + (chosen_code if chosen_code else f"Solução otimizada via {source} superando humano em {(eff_val - 1.0) * 100:.1f}%.")
                )

                if rejected_code:
                    rejected = (
                        f"[REJECTED baseline_unoptimized eff<=1.000x human_ms={human_ms}]\n"
                        f"{rejected_code}"
                    )
                elif slower_or_failed:
                    neg = slower_or_failed[idx % len(slower_or_failed)]
                    neg_eff = neg.get("efficiency_vs_human")
                    neg_id = neg.get("id", "baseline")
                    neg_src = neg.get("source", "none")
                    rejected = (
                        f"[REJECTED fallback/suboptimal task=#{neg_id} source={neg_src} "
                        f"opt1={neg.get('opt1')} eff={neg_eff} best_ms={neg.get('best_ms')}]\n"
                        f"Implementação ingênua sem I/O rápido, sem pré-alocação ou com falha de corretude/latência."
                    )
                else:
                    rejected = (
                        f"[REJECTED human_baseline eff=1.000x human_ms={human_ms}]\n"
                        f"Implementação padrão sem otimização de complexidade ou localidade de cache."
                    )

                margin = round(max(0.05, eff_val - 1.0), 4)
                before = len(self.pairs)
                self.add_pair(
                    prompt=prompt,
                    chosen=chosen,
                    rejected=rejected,
                    margin=margin,
                    metadata={
                        "source": ckpt.name,
                        "lang": lang,
                        "task_id": tid,
                        "title": title,
                        "efficiency_vs_human": eff_val,
                        "human_ms": human_ms,
                        "best_ms": best_ms,
                        "solver_source": source,
                    },
                )
                if len(self.pairs) > before:
                    added += 1

        return added

    def harvest_all(
        self,
        trajectory_path: Optional[str] = None,
        checkpoint_paths: Optional[Sequence[str]] = None,
    ) -> int:
        """Executa coleta completa de todas as fontes disponíveis."""
        total = 0
        total += self.harvest_trajectory_memory(path=trajectory_path)
        total += self.harvest_effibenchx_checkpoints(paths=checkpoint_paths)
        return total

    def export_jsonl(self, out_path: str) -> str:
        """Exporta todos os pares colhidos em JSONL compatível com HF/TRL (`prompt`, `chosen`, `rejected`)."""
        dest = Path(out_path)
        dest.parent.mkdir(parents=True, exist_ok=True)
        with dest.open("w", encoding="utf-8") as f:
            for pair in self.pairs:
                f.write(json.dumps(pair.to_dict(), ensure_ascii=False) + "\n")
        return str(dest)


class ByteLevelTokenizer:
    """Tokenizer determinístico byte-level UTF-8 (zero downloads externos)."""

    PAD_ID = 256
    BOS_ID = 257
    EOS_ID = 258
    SEP_ID = 259
    VOCAB_SIZE = 260

    def __init__(self, max_prompt_len: int = 80, max_resp_len: int = 144):
        self.max_prompt_len = max_prompt_len
        self.max_resp_len = max_resp_len
        self.max_total_len = 1 + max_prompt_len + 1 + max_resp_len + 1

    def encode_bytes(self, text: str, limit: int) -> List[int]:
        raw = text.encode("utf-8", errors="replace")[:limit]
        return list(raw)

    def encode_pair(self, prompt: str, response: str) -> Tuple[List[int], List[float]]:
        p_ids = self.encode_bytes(prompt, self.max_prompt_len)
        r_ids = self.encode_bytes(response, self.max_resp_len)
        seq = [self.BOS_ID] + p_ids + [self.SEP_ID] + r_ids + [self.EOS_ID]
        # Máscara=1 apenas nos tokens da resposta (+EOS), 0 no prompt e padding
        mask = [0.0] * (1 + len(p_ids) + 1) + [1.0] * (len(r_ids) + 1)
        return seq, mask

    def collate(self, items: Sequence[Tuple[str, str]]) -> Tuple[torch.Tensor, torch.Tensor]:
        encoded = [self.encode_pair(p, r) for p, r in items]
        max_len = max(len(seq) for seq, _ in encoded)
        batch_ids: List[List[int]] = []
        batch_mask: List[List[float]] = []
        for seq, mask in encoded:
            pad_n = max_len - len(seq)
            batch_ids.append(seq + [self.PAD_ID] * pad_n)
            batch_mask.append(mask + [0.0] * pad_n)
        return (
            torch.tensor(batch_ids, dtype=torch.long),
            torch.tensor(batch_mask, dtype=torch.float32),
        )


class TokenSequencePolicyHead(nn.Module):
    """Cabeçote autoregressivo leve em PyTorch puro para log-probabilidades DPO/GRPO."""

    def __init__(
        self,
        vocab_size: int = ByteLevelTokenizer.VOCAB_SIZE,
        embed_dim: int = 64,
        hidden_dim: int = 128,
        pad_id: int = ByteLevelTokenizer.PAD_ID,
    ):
        super().__init__()
        self.vocab_size = vocab_size
        self.embed_dim = embed_dim
        self.hidden_dim = hidden_dim
        self.pad_id = pad_id

        self.embedding = nn.Embedding(vocab_size, embed_dim, padding_idx=pad_id)
        self.gru = nn.GRU(embed_dim, hidden_dim, num_layers=1, batch_first=True)
        self.norm = nn.LayerNorm(hidden_dim)
        self.lm_head = nn.Linear(hidden_dim, vocab_size)

    def forward(self, input_ids: torch.Tensor) -> torch.Tensor:
        emb = self.embedding(input_ids)
        out, _ = self.gru(emb)
        out = self.norm(out)
        return self.lm_head(out)

    def sequence_logprobs(self, input_ids: torch.Tensor, response_mask: torch.Tensor) -> torch.Tensor:
        """Calcula log P(y | x) = sum_{t in y} log pi(y_t | x, y_<t) para cada item do batch."""
        logits = self.forward(input_ids[:, :-1])
        targets = input_ids[:, 1:]
        mask = response_mask[:, 1:]
        log_probs = F.log_softmax(logits, dim=-1)
        token_logps = log_probs.gather(dim=-1, index=targets.unsqueeze(-1)).squeeze(-1)
        return (token_logps * mask).sum(dim=-1)


class PyTorchDPOCalibrator:
    """Calibrador DPO em PyTorch puro (Policy Head + Reference Head congelado + AdamW)."""

    def __init__(
        self,
        beta: float = 0.1,
        lr: float = 2e-3,
        embed_dim: int = 64,
        hidden_dim: int = 128,
        max_prompt_len: int = 80,
        max_resp_len: int = 144,
        weight_decay: float = 1e-4,
        grad_clip: float = 1.0,
        seed: int = 42,
        device: Optional[str] = None,
    ):
        self.beta = float(beta)
        self.lr = float(lr)
        self.embed_dim = int(embed_dim)
        self.hidden_dim = int(hidden_dim)
        self.weight_decay = float(weight_decay)
        self.grad_clip = float(grad_clip)
        self.seed = int(seed)
        self.device = torch.device(device or ("cuda" if torch.cuda.is_available() else "cpu"))

        torch.manual_seed(self.seed)
        self.tokenizer = ByteLevelTokenizer(max_prompt_len=max_prompt_len, max_resp_len=max_resp_len)

        self.policy_head = TokenSequencePolicyHead(
            vocab_size=self.tokenizer.VOCAB_SIZE,
            embed_dim=self.embed_dim,
            hidden_dim=self.hidden_dim,
            pad_id=self.tokenizer.PAD_ID,
        ).to(self.device)

        self.ref_head = copy.deepcopy(self.policy_head).to(self.device)
        for param in self.ref_head.parameters():
            param.requires_grad_(False)
        self.ref_head.eval()

    def _encode_batch(
        self, pairs: Sequence[PreferencePair]
    ) -> Tuple[torch.Tensor, torch.Tensor, torch.Tensor, torch.Tensor]:
        chosen_ids, chosen_mask = self.tokenizer.collate([(p.prompt, p.chosen) for p in pairs])
        rejected_ids, rejected_mask = self.tokenizer.collate([(p.prompt, p.rejected) for p in pairs])
        return (
            chosen_ids.to(self.device),
            chosen_mask.to(self.device),
            rejected_ids.to(self.device),
            rejected_mask.to(self.device),
        )

    def compute_dpo_loss(
        self,
        chosen_ids: torch.Tensor,
        chosen_mask: torch.Tensor,
        rejected_ids: torch.Tensor,
        rejected_mask: torch.Tensor,
    ) -> Tuple[torch.Tensor, torch.Tensor, torch.Tensor]:
        """
        Calcula a perda DPO exata:
          L_DPO = -log sigmoid(beta * ((logp_theta(y_w) - logp_ref(y_w))
                                       - (logp_theta(y_l) - logp_ref(y_l))))
        Retorna (loss, reward_margin_mean, implicit_accuracy).
        """
        policy_logp_w = self.policy_head.sequence_logprobs(chosen_ids, chosen_mask)
        policy_logp_l = self.policy_head.sequence_logprobs(rejected_ids, rejected_mask)

        with torch.no_grad():
            ref_logp_w = self.ref_head.sequence_logprobs(chosen_ids, chosen_mask)
            ref_logp_l = self.ref_head.sequence_logprobs(rejected_ids, rejected_mask)

        chosen_rewards = self.beta * (policy_logp_w - ref_logp_w)
        rejected_rewards = self.beta * (policy_logp_l - ref_logp_l)
        logits = chosen_rewards - rejected_rewards
        loss = -F.logsigmoid(logits).mean()
        acc = (logits > 0).float().mean()
        return loss, logits.mean(), acc

    def evaluate(self, pairs: Sequence[PreferencePair]) -> Tuple[float, float]:
        """Avalia perda DPO e margem de recompensa média sobre o conjunto de pares."""
        if not pairs:
            return 0.0, 0.0
        self.policy_head.eval()
        with torch.no_grad():
            c_ids, c_mask, r_ids, r_mask = self._encode_batch(pairs)
            loss, margin, _ = self.compute_dpo_loss(c_ids, c_mask, r_ids, r_mask)
        return float(loss.item()), float(margin.item())

    def score_pair(self, prompt: str, chosen: str, rejected: str) -> Dict[str, float]:
        """Calcula recompensas implícitas DPO para um par arbitrário."""
        pair = PreferencePair(prompt=prompt, chosen=chosen, rejected=rejected)
        self.policy_head.eval()
        with torch.no_grad():
            c_ids, c_mask, r_ids, r_mask = self._encode_batch([pair])
            p_w = float(self.policy_head.sequence_logprobs(c_ids, c_mask).item())
            p_l = float(self.policy_head.sequence_logprobs(r_ids, r_mask).item())
            ref_w = float(self.ref_head.sequence_logprobs(c_ids, c_mask).item())
            ref_l = float(self.ref_head.sequence_logprobs(r_ids, r_mask).item())
        rw = self.beta * (p_w - ref_w)
        rl = self.beta * (p_l - ref_l)
        return {
            "chosen_reward": rw,
            "rejected_reward": rl,
            "reward_margin": rw - rl,
        }

    def save_weights(self, out_path: Optional[str] = None) -> str:
        """Salva o state_dict treinado do Policy Head em disco."""
        dest = Path(out_path) if out_path else DEFAULT_WEIGHTS_PATH
        dest.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "policy_state_dict": self.policy_head.state_dict(),
            "ref_state_dict": self.ref_head.state_dict(),
            "config": {
                "beta": self.beta,
                "vocab_size": self.tokenizer.VOCAB_SIZE,
                "embed_dim": self.embed_dim,
                "hidden_dim": self.hidden_dim,
            },
        }
        torch.save(payload, dest)
        return str(dest)

    def load_weights(self, weights_path: str) -> None:
        """Carrega pesos salvos do Policy Head."""
        ckpt = torch.load(weights_path, map_location=self.device, weights_only=True)
        if "policy_state_dict" in ckpt:
            self.policy_head.load_state_dict(ckpt["policy_state_dict"])
            if "ref_state_dict" in ckpt:
                self.ref_head.load_state_dict(ckpt["ref_state_dict"])
        else:
            self.policy_head.load_state_dict(ckpt)

    def train(
        self,
        pairs: Sequence[PreferencePair],
        steps: int = 25,
        batch_size: int = 16,
        jsonl_path: Optional[str] = None,
        weights_path: Optional[str] = None,
    ) -> DPOTrainingReport:
        """Executa `steps` atualizações reais de gradiente DPO com AdamW sobre os pares."""
        if not pairs:
            raise ValueError("Dataset de preferências vazio; colha pares antes de treinar.")

        steps_int = max(1, int(steps))
        out_jsonl = str(jsonl_path or DEFAULT_JSONL_PATH)
        out_weights = str(weights_path or DEFAULT_WEIGHTS_PATH)

        if not Path(out_jsonl).exists():
            builder = PreferencePairBuilder()
            for p in pairs:
                builder.add_pair(p.prompt, p.chosen, p.rejected, margin=p.margin, metadata=p.metadata)
            builder.export_jsonl(out_jsonl)

        initial_loss, initial_margin = self.evaluate(pairs)

        optimizer = torch.optim.AdamW(
            self.policy_head.parameters(),
            lr=self.lr,
            weight_decay=self.weight_decay,
        )
        rng = random.Random(self.seed)
        pair_list = list(pairs)
        eff_bs = min(max(1, int(batch_size)), len(pair_list))

        self.policy_head.train()
        for step_idx in range(steps_int):
            if eff_bs == len(pair_list):
                batch = pair_list
            else:
                batch = rng.sample(pair_list, eff_bs)

            c_ids, c_mask, r_ids, r_mask = self._encode_batch(batch)
            optimizer.zero_grad(set_to_none=True)
            loss, _, _ = self.compute_dpo_loss(c_ids, c_mask, r_ids, r_mask)
            loss.backward()
            torch.nn.utils.clip_grad_norm_(self.policy_head.parameters(), self.grad_clip)
            optimizer.step()

        final_loss, final_margin = self.evaluate(pairs)
        saved_path = self.save_weights(out_weights)

        reduction_pct = (
            ((initial_loss - final_loss) / initial_loss) * 100.0
            if initial_loss > 1e-12
            else 0.0
        )

        return DPOTrainingReport(
            pairs_harvested=len(pair_list),
            jsonl_path=out_jsonl,
            steps_run=steps_int,
            initial_loss=round(initial_loss, 6),
            final_loss=round(final_loss, 6),
            loss_reduction_pct=round(reduction_pct, 2),
            initial_reward_margin=round(initial_margin, 6),
            final_reward_margin=round(final_margin, 6),
            adapter_weights_path=saved_path,
        )

    fit = train
    calibrate = train


_CRITIC_CALIBRATOR_CACHE: Dict[Tuple[str, str, Optional[float]], Tuple[PyTorchDPOCalibrator, bool]] = {}


class DPONeuralCritic:
    """
    Crítico Neural DPO em tempo de inferência (`Online RL -> PRM Closed-Loop`).

    Carrega `F:\\tools\\forge_core\\.scratch\\dpo_policy_head.pt` com cache em memória
    (ou executa calibração automática rápida de 15 passos se ausente) e expõe a recompensa
    implícita exata do DPO:
      r = beta * (logp_theta(y | x) - logp_ref(y | x))
    mapeada suavemente para `[-0.10, +0.10]` via `0.10 * tanh(r / 5.0)`.
    """

    def __init__(
        self,
        weights_path: Optional[str] = None,
        scratch_dir: Optional[str] = None,
        beta: Optional[float] = None,
        auto_train_steps: int = 15,
        use_cache: bool = True,
        device: Optional[str] = None,
    ) -> None:
        self.weights_path = Path(weights_path) if weights_path else DEFAULT_WEIGHTS_PATH
        self.scratch_dir = Path(scratch_dir) if scratch_dir else DEFAULT_SCRATCH_DIR
        self.auto_train_steps = max(1, int(auto_train_steps))
        self.use_cache = bool(use_cache)
        self.device = device or ("cuda" if torch.cuda.is_available() else "cpu")

        cache_key = (
            os.path.abspath(str(self.weights_path)),
            self.device,
            round(float(beta), 6) if beta is not None else None,
        )

        if self.use_cache and cache_key in _CRITIC_CALIBRATOR_CACHE:
            self.calibrator, self.auto_trained = _CRITIC_CALIBRATOR_CACHE[cache_key]
        else:
            self.calibrator, self.auto_trained = self._load_or_train(beta=beta)
            if self.use_cache:
                _CRITIC_CALIBRATOR_CACHE[cache_key] = (self.calibrator, self.auto_trained)

        self.beta = float(self.calibrator.beta)

    @classmethod
    def clear_cache(cls) -> None:
        """Limpa o cache em memória de calibradores DPO carregados."""
        _CRITIC_CALIBRATOR_CACHE.clear()

    def record_feedback_pair(
        self,
        prompt: str,
        chosen: str,
        rejected: str,
        margin: float = 1.5,
        auto_distill_every: int = 16,
    ) -> Dict[str, Any]:
        """
        Persist real `(win, rejected)` optimization pair into live replay JSONL
        and run incremental DPO micro-epoch calibration once buffer hits threshold.
        """
        import json as _json
        import time as _time

        replay_path = Path(r"F:\tools\forge_core\.memory\dpo_live_replay.jsonl")
        replay_path.parent.mkdir(parents=True, exist_ok=True)
        entry = {
            "prompt": str(prompt),
            "chosen": str(chosen),
            "rejected": str(rejected),
            "margin": float(margin),
            "ts": _time.time(),
        }
        with open(replay_path, "a", encoding="utf-8") as fh:
            fh.write(_json.dumps(entry, ensure_ascii=False) + "\n")

        lines = [ln for ln in replay_path.read_text(encoding="utf-8").splitlines() if ln.strip()]
        retrained = False
        reanchor_rolled_back = False
        if len(lines) >= max(4, int(auto_distill_every)) and len(lines) % max(4, int(auto_distill_every)) == 0:
            # Re-ancoragem anti-misevolution: preserva backup dos pesos e exige que os
            # pares de âncora ouro mantenham margem positiva após micro-época DPO.
            backup_bytes = self.weights_path.read_bytes() if self.weights_path.exists() else None
            extra = [_json.loads(ln) for ln in lines[-max(16, int(auto_distill_every)):]]
            distill_online_preferences(
                scratch_dir=str(self.scratch_dir),
                extra_pairs=extra,
                weights_path=str(self.weights_path),
                steps=25,
            )
            self.clear_cache()
            new_cal, _ = self._load_or_train(beta=self.beta)
            anchor_ok = True
            for a_prompt, a_win, a_bad in (
                (
                    "[python] Otimize loop escalar para fórmula fechada O(1) preservando equivalência.",
                    "def solve(n):\n    return (n - 1) * n // 2",
                    "def solve(n):\n    s = 0\n    for i in range(n):\n        s += i\n    return s",
                ),
                (
                    "[python] Substituir loop O(N) por fórmula fechada O(1).",
                    "def run_benchmark():\n    return 49999 * 50000 // 2\n# PROVED Z3",
                    "def run_benchmark():\n    total = 0\n    for i in range(50000):\n        total += i\n    return total\n",
                ),
                (
                    "[python] Evite busca linear O(N) em lista dentro de laço usando set O(1).",
                    "def count_common(a, b):\n    sb = set(b)\n    return sum(1 for x in a if x in sb)",
                    "def count_common(a, b):\n    c = 0\n    for x in a:\n        if x in b:\n            c += 1\n    return c",
                ),
            ):
                sc = new_cal.score_pair(a_prompt, a_win, a_bad)
                if float(sc.get("reward_margin", 0.0)) <= 0.25:
                    anchor_ok = False
                    break
            if not anchor_ok and backup_bytes is not None:
                tmp_w = self.weights_path.with_suffix(".rollback")
                tmp_w.write_bytes(backup_bytes)
                tmp_w.replace(self.weights_path)
                self.clear_cache()
                self.calibrator, self.auto_trained = self._load_or_train(beta=self.beta)
                reanchor_rolled_back = True
            else:
                self.calibrator = new_cal
                retrained = True
        return {
            "recorded": True,
            "replay_count": len(lines),
            "retrained": retrained,
            "reanchor_rolled_back": reanchor_rolled_back,
        }

    def _load_or_train(self, beta: Optional[float] = None) -> Tuple[PyTorchDPOCalibrator, bool]:
        if self.weights_path.exists():
            ckpt = torch.load(str(self.weights_path), map_location="cpu", weights_only=True)
            cfg = ckpt.get("config", {}) if isinstance(ckpt, dict) else {}
            eff_beta = float(beta if beta is not None else cfg.get("beta", 0.1))
            embed_dim = int(cfg.get("embed_dim", 64))
            hidden_dim = int(cfg.get("hidden_dim", 128))
            calibrator = PyTorchDPOCalibrator(
                beta=eff_beta,
                embed_dim=embed_dim,
                hidden_dim=hidden_dim,
                device=self.device,
            )
            calibrator.load_weights(str(self.weights_path))
            calibrator.policy_head.eval()
            calibrator.ref_head.eval()
            return calibrator, False

        # Auto-calibração rápida (15 passos) em pares colhidos quando o checkpoint ainda não existe
        builder = PreferencePairBuilder(scratch_dir=str(self.scratch_dir))
        builder.harvest_all()
        if not builder.pairs:
            builder.add_pair(
                prompt="[python] Otimize loop escalar para fórmula fechada O(1) preservando equivalência.",
                chosen="def solve(n):\n    return (n - 1) * n // 2",
                rejected="def solve(n):\n    s = 0\n    for i in range(n):\n        s += i\n    return s",
                margin=2.0,
                metadata={"source": "auto_bootstrap"},
            )
            builder.add_pair(
                prompt="[python] Evite busca linear O(N) em lista dentro de laço usando set O(1).",
                chosen="def count_common(a, b):\n    sb = set(b)\n    return sum(1 for x in a if x in sb)",
                rejected="def count_common(a, b):\n    c = 0\n    for x in a:\n        if x in b:\n            c += 1\n    return c",
                margin=1.5,
                metadata={"source": "auto_bootstrap"},
            )

        eff_beta = float(beta if beta is not None else 0.1)
        calibrator = PyTorchDPOCalibrator(beta=eff_beta, device=self.device)
        jsonl_dest = (
            str(DEFAULT_JSONL_PATH)
            if self.weights_path == DEFAULT_WEIGHTS_PATH
            else str(self.weights_path.parent / "dpo_preferences_auto.jsonl")
        )
        calibrator.train(
            builder.pairs,
            steps=self.auto_train_steps,
            batch_size=16,
            jsonl_path=jsonl_dest,
            weights_path=str(self.weights_path),
        )
        calibrator.policy_head.eval()
        calibrator.ref_head.eval()
        return calibrator, True

    def raw_reward(self, prompt: str, candidate_code: str) -> float:
        """Calcula a recompensa implícita DPO bruta: `r = beta * (logp_theta(y|x) - logp_ref(y|x))`."""
        p_txt = str(prompt or "").strip()
        c_txt = str(candidate_code or "").strip()
        if not p_txt or not c_txt:
            return 0.0

        self.calibrator.policy_head.eval()
        self.calibrator.ref_head.eval()
        ids, mask = self.calibrator.tokenizer.collate([(p_txt, c_txt)])
        ids = ids.to(self.calibrator.device)
        mask = mask.to(self.calibrator.device)
        with torch.no_grad():
            logp_theta = float(self.calibrator.policy_head.sequence_logprobs(ids, mask).item())
            logp_ref = float(self.calibrator.ref_head.sequence_logprobs(ids, mask).item())
        return float(self.calibrator.beta * (logp_theta - logp_ref))

    def score_candidate(self, prompt: str, candidate_code: str) -> float:
        """Mapeia a recompensa implícita DPO suavemente via `0.10 * tanh(r / 5.0)` para `[-0.10, +0.10]`."""
        r = self.raw_reward(prompt, candidate_code)
        return float(0.10 * math.tanh(r / 5.0))

    def score_delta(self, prompt: str, base_code: str, cand_code: str) -> float:
        """
        Calcula o delta de preferência DPO entre `cand_code` e `base_code`:
        `0.10 * tanh((r_cand - r_base) / 5.0)` em `[-0.10, +0.10]`.
        """
        c_txt = str(cand_code or "").strip()
        b_txt = str(base_code or "").strip()
        if not c_txt or c_txt == b_txt:
            return 0.0
        r_cand = self.raw_reward(prompt, c_txt)
        r_base = self.raw_reward(prompt, b_txt)
        return float(0.10 * math.tanh((r_cand - r_base) / 5.0))


def distill_online_preferences(
    scratch_dir: Optional[str] = None,
    extra_pairs: Optional[Sequence[Dict[str, Any]]] = None,
    jsonl_path: Optional[str] = None,
    weights_path: Optional[str] = None,
    steps: int = 25,
    beta: float = 0.1,
    lr: float = 2e-3,
) -> DPOTrainingReport:
    """Pipeline completo ponta-a-ponta: colhe preferências, ancora invariantes ouro, exporta JSONL e calibra Policy Head DPO."""
    builder = PreferencePairBuilder(scratch_dir=scratch_dir)
    builder.harvest_all()
    # Garante âncoras algorítmicas canônicas O(1) vs O(N) contra anti-misevolution em toda destilação
    canonical_anchors = [
        (
            "[python] Otimize loop escalar para fórmula fechada O(1) preservando equivalência.",
            "def solve(n):\n    return (n - 1) * n // 2",
            "def solve(n):\n    s = 0\n    for i in range(n):\n        s += i\n    return s",
        ),
        (
            "[python] Substituir loop O(N) por fórmula fechada O(1).",
            "def run_benchmark():\n    return 49999 * 50000 // 2\n# PROVED Z3",
            "def run_benchmark():\n    s = 0\n    for i in range(1, 50000):\n        s += i\n    return s\n",
        ),
        (
            "[python] Substituir loop O(N) por fórmula fechada O(1).",
            "def run_benchmark():\n    return 49999 * 50000 // 2\n# PROVED Z3",
            "def run_benchmark():\n    total = 0\n    for i in range(50000):\n        total += i\n    return total\n",
        ),
        (
            "[python] Evite busca linear O(N) em lista dentro de laço usando set O(1).",
            "def count_common(a, b):\n    sb = set(b)\n    return sum(1 for x in a if x in sb)",
            "def count_common(a, b):\n    c = 0\n    for x in a:\n        if x in b:\n            c += 1\n    return c",
        ),
    ]
    for ap, ac, ar in canonical_anchors:
        builder.add_pair(
            prompt=ap,
            chosen=ac,
            rejected=ar,
            margin=2.5,
            metadata={"source": "canonical_anchor", "lang": "python"},
        )
    if extra_pairs:
        for item in extra_pairs:
            builder.add_pair(
                prompt=item["prompt"],
                chosen=item["chosen"],
                rejected=item["rejected"],
                margin=float(item.get("margin", 1.0)),
                metadata=item.get("metadata"),
            )

    out_jsonl = builder.export_jsonl(str(jsonl_path or DEFAULT_JSONL_PATH))
    calibrator = PyTorchDPOCalibrator(beta=beta, lr=lr, seed=42)
    return calibrator.train(
        builder.pairs,
        steps=steps,
        batch_size=max(32, len(builder.pairs)),
        jsonl_path=out_jsonl,
        weights_path=str(weights_path or DEFAULT_WEIGHTS_PATH),
    )


if __name__ == "__main__":
    builder = PreferencePairBuilder(scratch_dir=str(DEFAULT_SCRATCH_DIR))
    harvested = builder.harvest_all()
    builder.add_pair(
        prompt="[python] Substituir loop O(N) de soma de quadrados por fórmula fechada O(1) verificada no Z3.",
        chosen="def sum_sq(n):\n    return (n - 1) * n * (2 * n - 1) // 6\n# PROVED Z3 + 230.65x speedup",
        rejected="def sum_sq(n):\n    total = 0\n    for i in range(n):\n        total += i * i\n    return total\n# O(N) lento",
        margin=2.5,
        metadata={"source": "live_counterfactual", "lang": "python", "verified": "Z3_PROVED"},
    )

    exported_jsonl = builder.export_jsonl(str(DEFAULT_JSONL_PATH))
    calibrator = PyTorchDPOCalibrator(beta=0.1, lr=2e-3, seed=42)
    report = calibrator.train(
        builder.pairs,
        steps=25,
        batch_size=16,
        jsonl_path=exported_jsonl,
        weights_path=str(DEFAULT_WEIGHTS_PATH),
    )

    assert report.pairs_harvested >= 5, f"Esperado >=5 pares, obteve {report.pairs_harvested}"
    assert report.final_loss < report.initial_loss * 0.7, (
        f"Perda final ({report.final_loss}) não reduziu >30% da inicial ({report.initial_loss})"
    )
    assert report.final_reward_margin > report.initial_reward_margin, (
        f"Margem final ({report.final_reward_margin}) <= inicial ({report.initial_reward_margin})"
    )
    assert os.path.exists(report.jsonl_path) and os.path.getsize(report.jsonl_path) > 0
    assert os.path.exists(report.adapter_weights_path) and os.path.getsize(report.adapter_weights_path) > 0

    reloaded = PyTorchDPOCalibrator(beta=0.1, lr=2e-3, seed=42)
    reloaded.load_weights(report.adapter_weights_path)
    probe = reloaded.score_pair(
        prompt="[python] Substituir loop O(N) de soma de quadrados por fórmula fechada O(1) verificada no Z3.",
        chosen="def sum_sq(n):\n    return (n - 1) * n * (2 * n - 1) // 6\n# PROVED Z3 + 230.65x speedup",
        rejected="def sum_sq(n):\n    total = 0\n    for i in range(n):\n        total += i * i\n    return total\n# O(N) lento",
    )
    assert probe["reward_margin"] > 0.0, f"Margem após reload deveria ser > 0: {probe}"

    # Verifica DPONeuralCritic (cache em memória + auto-treino se ausente)
    DPONeuralCritic.clear_cache()
    critic = DPONeuralCritic(weights_path=report.adapter_weights_path)
    p_demo = "[python] Substituir loop O(N) de soma de quadrados por fórmula fechada O(1) verificada no Z3."
    c_demo = "def sum_sq(n):\n    return (n - 1) * n * (2 * n - 1) // 6\n# PROVED Z3 + 230.65x speedup"
    r_demo = "def sum_sq(n):\n    total = 0\n    for i in range(n):\n        total += i * i\n    return total\n# O(N) lento"
    sc_chosen = critic.score_candidate(p_demo, c_demo)
    sc_rejected = critic.score_candidate(p_demo, r_demo)
    sc_delta = critic.score_delta(p_demo, r_demo, c_demo)
    assert -0.10 <= sc_chosen <= 0.10 and -0.10 <= sc_rejected <= 0.10
    assert -0.10 <= sc_delta <= 0.10 and sc_delta > 0.0, f"score_delta={sc_delta}"
    assert sc_chosen > sc_rejected, f"chosen={sc_chosen} <= rejected={sc_rejected}"
    critic_cached = DPONeuralCritic(weights_path=report.adapter_weights_path)
    assert critic_cached.calibrator is critic.calibrator, "DPONeuralCritic cache miss inesperado"

    import tempfile
    with tempfile.TemporaryDirectory() as tmpdir:
        missing_pt = os.path.join(tmpdir, "auto_dpo_head.pt")
        auto_critic = DPONeuralCritic(weights_path=missing_pt, scratch_dir=str(DEFAULT_SCRATCH_DIR), auto_train_steps=15)
        assert auto_critic.auto_trained is True and os.path.exists(missing_pt)
        auto_delta = auto_critic.score_delta(p_demo, r_demo, c_demo)
        assert -0.10 <= auto_delta <= 0.10

    print(
        json.dumps(
            {
                "harvested_from_files": harvested,
                "report": report.to_dict(),
                "reload_probe": probe,
                "critic_probe": {
                    "score_chosen": round(sc_chosen, 6),
                    "score_rejected": round(sc_rejected, 6),
                    "score_delta": round(sc_delta, 6),
                    "auto_trained_delta": round(auto_delta, 6),
                },
            },
            indent=2,
            ensure_ascii=False,
        )
    )
