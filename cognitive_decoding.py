#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
SOTA v5 Frontier 2 — Cognitive Decoding, LEAP Principle Extraction & PVG Co-Evolution.

Implements three complementary inference-time & formal-verification mechanisms:
  1. `LiveLogprobEntropyDecoder`: OptiLLM-style real-time logprob Shannon Entropy (H_t)
     and Varentropy (V_t) decoding over OpenAI-compatible `/v1/chat/completions`
     endpoints (e.g. local llama-server on `http://127.0.0.1:8088/v1/chat/completions`),
     compatible with `ThermodynamicPhaseNavigator` thresholds (`entropy_threshold=0.70`,
     `varentropy_threshold=0.25`). Triggers adaptive `best_of_k` temperature-shifted
     resampling when uncertainty spikes (`Q3_confident_trap` or `Q4_cognitive_fog`),
     selecting the candidate with the best perplexity + self-consistency score.
  2. `LEAPPrincipleExtractor`: Harvests episodic trajectories from
     `F:\\tools\\forge_core\\.scratch\\_trajectory_memory.json` and optional
     `AccumulatedConstraintSynthesizer` counterexamples, distilling compact low-level
     and high-level algorithmic principles (`<LEAP_PRINCIPLES>...</LEAP_PRINCIPLES>`)
     to steer synthesis away from recurring bugs (off-by-one bounds, allocation
     thrashing, slow `endl` flushing, overhead regressions).
  3. `AdversarialCoevolutionProver`: Prover-Verifier Game (PVG) + co-evolutionary
     adversarial fuzzer for Python functions. Co-evolves hostile inputs (edge integers,
     negative bounds, AST-extracted boundary off-by-ones, empty/duplicate collections)
     and sneaky AST mutants to measure semantic equivalence and verifier strength.

100% Python stdlib (zero mandatory third-party dependencies).
"""

from __future__ import annotations

import ast
import copy
from dataclasses import asdict, dataclass, field
import json
import math
import os
import random
import re
import subprocess
import sys
import tempfile
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, Dict, List, Optional, Sequence, Tuple


DEFAULT_TRAJECTORY_PATH = os.path.join(
    os.path.dirname(os.path.abspath(__file__)),
    ".scratch",
    "_trajectory_memory.json",
)
DEFAULT_LLM_URL = "http://127.0.0.1:8088/v1/chat/completions"

LN_2 = math.log(2.0)


# ---------------------------------------------------------------------------
# 1. OptiLLM-style Live Logprob Entropy & Varentropy Decoder
# ---------------------------------------------------------------------------

@dataclass
class TokenEntropyMetric:
    """Per-token base-2 Shannon entropy and varentropy statistics."""

    token: str
    logprob: float
    entropy_h: float
    varentropy_v: float
    h_norm: float
    v_norm: float
    quadrant: str


@dataclass
class EntropyDecodeResult:
    """Result returned by `LiveLogprobEntropyDecoder.decode`."""

    content: str
    tokens_used: int
    mean_entropy: float
    mean_varentropy: float
    max_varentropy: float
    high_varentropy_tokens: int
    phase_quadrant: str
    resamples_triggered: int
    branches_evaluated: int
    perplexity: float = 1.0
    branch_details: List[Dict[str, Any]] = field(default_factory=list)

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


class LiveLogprobEntropyDecoder:
    """
    Calls an OpenAI-compatible chat completions endpoint with `logprobs=True, top_logprobs=5`
    to compute real-time base-2 Shannon Entropy H_t and Varentropy V_t, classify cognitive
    phase space (`Q1`..`Q4` compatible with `ThermodynamicPhaseNavigator`), and trigger
    adaptive `best_of_k` resampling on `Q3_confident_trap` / `Q4_cognitive_fog`.
    """

    Q1 = "Q1_deterministic_greedy"
    Q2 = "Q2_speculative_branch"
    Q3 = "Q3_confident_trap"
    Q4 = "Q4_cognitive_fog"

    def __init__(
        self,
        base_url: str = DEFAULT_LLM_URL,
        model: Optional[str] = None,
        api_key: str = "",
        entropy_threshold: float = 0.70,
        varentropy_threshold: float = 0.25,
        top_logprobs: int = 5,
        best_of_k: int = 3,
        timeout_s: float = 30.0,
        disable_thinking_prefix: bool = True,
    ):
        if base_url.endswith("/chat/completions"):
            self.endpoint_url = base_url
        elif base_url.endswith("/v1"):
            self.endpoint_url = f"{base_url}/chat/completions"
        else:
            self.endpoint_url = f"{base_url.rstrip('/')}/v1/chat/completions"

        self.api_key = api_key or os.environ.get("AETHERMIND_API_KEY", "")
        self.entropy_threshold = float(entropy_threshold)
        self.varentropy_threshold = float(varentropy_threshold)
        self.top_logprobs = max(2, int(top_logprobs))
        self.best_of_k = max(2, int(best_of_k))
        self.timeout_s = float(timeout_s)
        self.disable_thinking_prefix = bool(disable_thinking_prefix)
        self.model = model or self._discover_model()

    @staticmethod
    def _is_localhost(url: str) -> bool:
        host = (urllib.parse.urlparse(url).hostname or "").lower()
        return host in ("127.0.0.1", "localhost", "::1")

    def _open_request(self, req: urllib.request.Request, timeout: float) -> Dict[str, Any]:
        if self._is_localhost(req.full_url):
            opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
            with opener.open(req, timeout=timeout) as resp:
                return json.loads(resp.read().decode("utf-8"))
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8"))

    def _discover_model(self) -> str:
        models_url = re.sub(r"/chat/completions/?$", "/models", self.endpoint_url)
        headers = {"Content-Type": "application/json"}
        if self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"
        try:
            req = urllib.request.Request(models_url, headers=headers, method="GET")
            info = self._open_request(req, timeout=2.5)
            items = info.get("data") or info.get("models") or []
            if items and isinstance(items, list):
                return str(items[0].get("id") or items[0].get("model") or "default")
        except Exception:
            pass
        return "default"

    @staticmethod
    def compute_token_entropy_varentropy(
        top_logprobs: Sequence[Dict[str, Any]],
        fallback_logprob: float = 0.0,
    ) -> Tuple[float, float, float, float]:
        """
        Computes base-2 Shannon entropy H_t, varentropy V_t, and normalized
        (h_norm, v_norm) compatible with `ThermodynamicPhaseNavigator`.
        """
        probs: List[float] = []
        for entry in top_logprobs:
            lp = entry.get("logprob")
            if lp is None:
                continue
            p = math.exp(float(lp))
            if p > 1e-12:
                probs.append(p)

        if not probs:
            p0 = math.exp(float(fallback_logprob)) if fallback_logprob <= 0.0 else 1.0
            probs = [max(1e-12, min(1.0, p0))]

        n = len(probs)
        if n <= 1:
            return 0.0, 0.0, 0.0, 0.0

        total = sum(probs)
        if total <= 0.0:
            return 0.0, 0.0, 0.0, 0.0

        norm_probs = [p / total for p in probs]
        surprises = [-math.log2(max(p, 1e-12)) for p in norm_probs]
        h_t = sum(p * u for p, u in zip(norm_probs, surprises))
        v_t = sum(p * ((u - h_t) ** 2) for p, u in zip(norm_probs, surprises))

        max_h = math.log2(n)
        h_norm = (h_t / max_h) if max_h > 0.0 else 0.0
        v_norm = (v_t / (max_h * max_h)) if max_h > 0.0 else 0.0
        return h_t, v_t, h_norm, v_norm

    def classify_phase(self, h_norm: float, v_norm: float) -> str:
        """4-quadrant phase classification matching `ThermodynamicPhaseNavigator`."""
        is_high_h = h_norm >= self.entropy_threshold
        is_high_v = v_norm >= self.varentropy_threshold
        if not is_high_h and not is_high_v:
            return self.Q1
        if is_high_h and not is_high_v:
            return self.Q2
        if not is_high_h and is_high_v:
            return self.Q3
        return self.Q4

    def _prepare_messages(
        self,
        messages: List[Dict[str, str]],
        enable_thinking: Optional[bool],
    ) -> List[Dict[str, str]]:
        prepared = [dict(m) for m in messages]
        use_no_think = (
            (not enable_thinking)
            if enable_thinking is not None
            else self.disable_thinking_prefix
        )
        if use_no_think and prepared:
            for idx in range(len(prepared) - 1, -1, -1):
                if prepared[idx].get("role") == "user":
                    txt = prepared[idx].get("content", "")
                    if "/no_think" not in txt and "/think" not in txt:
                        prepared[idx]["content"] = f"/no_think {txt}"
                    break
        return prepared

    def _call_once(
        self,
        messages: List[Dict[str, str]],
        temperature: float,
        max_tokens: int,
        seed: Optional[int] = None,
    ) -> Dict[str, Any]:
        payload: Dict[str, Any] = {
            "model": self.model,
            "messages": messages,
            "temperature": round(float(temperature), 4),
            "max_tokens": int(max_tokens),
            "logprobs": True,
            "top_logprobs": self.top_logprobs,
        }
        if seed is not None:
            payload["seed"] = int(seed)

        headers = {"Content-Type": "application/json"}
        if self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"

        req = urllib.request.Request(
            self.endpoint_url,
            data=json.dumps(payload).encode("utf-8"),
            headers=headers,
            method="POST",
        )
        raw = self._open_request(req, timeout=self.timeout_s)
        return self._analyze_response(raw, temperature=temperature)

    def _analyze_response(self, raw: Dict[str, Any], temperature: float) -> Dict[str, Any]:
        choices = raw.get("choices") or []
        if not choices:
            raise RuntimeError(f"LLM response missing choices: {raw}")

        choice = choices[0]
        msg = choice.get("message") or {}
        content = (msg.get("content") or "").strip()
        if not content:
            content = (msg.get("reasoning_content") or "").strip()

        lp_block = (choice.get("logprobs") or {}).get("content") or []
        token_metrics: List[TokenEntropyMetric] = []
        logprobs_list: List[float] = []

        for item in lp_block:
            tok = str(item.get("token", ""))
            tok_lp = float(item.get("logprob", 0.0))
            logprobs_list.append(tok_lp)
            tops = item.get("top_logprobs") or [{"token": tok, "logprob": tok_lp}]
            h_t, v_t, hn_t, vn_t = self.compute_token_entropy_varentropy(tops, tok_lp)
            q_t = self.classify_phase(hn_t, vn_t)
            token_metrics.append(
                TokenEntropyMetric(
                    token=tok,
                    logprob=tok_lp,
                    entropy_h=h_t,
                    varentropy_v=v_t,
                    h_norm=hn_t,
                    v_norm=vn_t,
                    quadrant=q_t,
                )
            )

        usage = raw.get("usage") or {}
        tokens_used = int(usage.get("completion_tokens") or len(token_metrics))

        if token_metrics:
            n_tok = len(token_metrics)
            mean_h = sum(m.entropy_h for m in token_metrics) / n_tok
            mean_v = sum(m.varentropy_v for m in token_metrics) / n_tok
            max_v = max(m.varentropy_v for m in token_metrics)
            mean_hn = sum(m.h_norm for m in token_metrics) / n_tok
            mean_vn = sum(m.v_norm for m in token_metrics) / n_tok
            high_v_tokens = sum(
                1 for m in token_metrics if m.v_norm >= self.varentropy_threshold
            )
            high_h_tokens = sum(
                1 for m in token_metrics if m.h_norm >= self.entropy_threshold
            )
            q3_tokens = sum(1 for m in token_metrics if m.quadrant == self.Q3)
            q4_tokens = sum(1 for m in token_metrics if m.quadrant == self.Q4)

            # Sequence-level phase integrates mean thermodynamics + branching spikes
            # so greedy continuations do not mask multi-token Q3/Q4 uncertainty spikes.
            high_v_ratio = high_v_tokens / n_tok
            high_h_ratio = high_h_tokens / n_tok
            seq_high_h = (mean_hn >= self.entropy_threshold) or (high_h_ratio >= 0.25) or (q4_tokens >= 2)
            seq_high_v = (
                (mean_vn >= self.varentropy_threshold)
                or (high_v_ratio >= 0.15)
                or ((q3_tokens + q4_tokens) >= 3)
            )
            if not seq_high_h and not seq_high_v:
                phase_quadrant = self.Q1
            elif seq_high_h and not seq_high_v:
                phase_quadrant = self.Q2
            elif not seq_high_h and seq_high_v:
                phase_quadrant = self.Q3
            else:
                phase_quadrant = self.Q4

            mean_lp = sum(logprobs_list) / max(1, len(logprobs_list))
            perplexity = math.exp(-max(-20.0, min(0.0, mean_lp)))
        else:
            mean_h = mean_v = max_v = 0.0
            high_v_tokens = 0
            phase_quadrant = self.Q1
            perplexity = 1.0

        return {
            "content": content,
            "tokens_used": tokens_used,
            "mean_entropy": round(mean_h, 4),
            "mean_varentropy": round(mean_v, 4),
            "max_varentropy": round(max_v, 4),
            "high_varentropy_tokens": high_v_tokens,
            "phase_quadrant": phase_quadrant,
            "perplexity": round(perplexity, 4),
            "temperature": round(float(temperature), 4),
            "token_count_logged": len(token_metrics),
        }

    @staticmethod
    def _token_set(text: str) -> set[str]:
        return set(re.findall(r"[a-zA-Z0-9_]+", text.lower()))

    @classmethod
    def _text_similarity(cls, a: str, b: str) -> float:
        sa, sb = cls._token_set(a), cls._token_set(b)
        if not sa and not sb:
            return 1.0 if a.strip() == b.strip() else 0.0
        if not sa or not sb:
            return 0.0
        return len(sa & sb) / len(sa | sb)

    @classmethod
    def _select_best_branch(cls, branches: List[Dict[str, Any]]) -> Dict[str, Any]:
        """Selects candidate balancing lowest perplexity and highest inter-branch consistency."""
        if len(branches) == 1:
            return branches[0]

        scored: List[Tuple[float, int, Dict[str, Any]]] = []
        for idx, cand in enumerate(branches):
            if len(branches) > 1:
                sims = [
                    cls._text_similarity(cand["content"], other["content"])
                    for j, other in enumerate(branches)
                    if j != idx
                ]
                consistency = sum(sims) / len(sims)
            else:
                consistency = 1.0

            ppl = max(1.0, float(cand.get("perplexity", 1.0)))
            inv_ppl = 1.0 / (1.0 + math.log(ppl))
            non_empty_bonus = 0.25 if cand["content"] else -1.0
            score = (0.55 * consistency) + (0.45 * inv_ppl) + non_empty_bonus
            cand["consistency_score"] = round(consistency, 4)
            cand["selection_score"] = round(score, 4)
            scored.append((score, -idx, cand))

        scored.sort(key=lambda x: (x[0], x[1]), reverse=True)
        return scored[0][2]

    def decode(
        self,
        prompt: Optional[str] = None,
        *,
        messages: Optional[List[Dict[str, str]]] = None,
        system_prompt: Optional[str] = None,
        temperature: float = 0.2,
        max_tokens: int = 128,
        best_of_k: Optional[int] = None,
        enable_thinking: Optional[bool] = None,
        force_resample: bool = False,
    ) -> EntropyDecodeResult:
        """
        Decodes a response with live per-token logprob H/V tracking and adaptive
        multi-branch resampling (`best_of_k` with temperature shift) on Q3/Q4 spikes.
        """
        if messages is None:
            if prompt is None:
                raise ValueError("Provide either `prompt` or `messages`.")
            messages = []
            if system_prompt:
                messages.append({"role": "system", "content": system_prompt})
            messages.append({"role": "user", "content": prompt})

        prepared = self._prepare_messages(messages, enable_thinking=enable_thinking)
        k = self.best_of_k if best_of_k is None else max(2, int(best_of_k))

        primary = self._call_once(prepared, temperature=temperature, max_tokens=max_tokens, seed=42)
        branches = [primary]
        resamples_triggered = 0

        spike_detected = primary["phase_quadrant"] in (self.Q3, self.Q4)
        if spike_detected or force_resample:
            resamples_triggered = 1
            if primary["phase_quadrant"] == self.Q4:
                raw_shifts = [
                    max(0.05, temperature - 0.15),
                    min(1.2, temperature + 0.15),
                    min(1.3, temperature + 0.35),
                ]
            else:
                raw_shifts = [
                    max(0.05, temperature - 0.10),
                    min(1.2, temperature + 0.25),
                    min(1.3, temperature + 0.45),
                ]
            # Ensure exactly `k` extra temperature-shifted branches (clamped & varied)
            temps: List[float] = []
            for i in range(k):
                base_t = raw_shifts[i % len(raw_shifts)]
                jitter = 0.05 * (i // len(raw_shifts))
                temps.append(round(min(1.4, max(0.05, base_t + jitter)), 3))

            for idx, b_temp in enumerate(temps):
                branch = self._call_once(
                    prepared,
                    temperature=b_temp,
                    max_tokens=max_tokens,
                    seed=100 + idx,
                )
                branches.append(branch)

        winner = self._select_best_branch(branches)
        total_tokens = sum(int(b["tokens_used"]) for b in branches)

        return EntropyDecodeResult(
            content=winner["content"],
            tokens_used=total_tokens,
            mean_entropy=winner["mean_entropy"],
            mean_varentropy=winner["mean_varentropy"],
            max_varentropy=max(b["max_varentropy"] for b in branches),
            high_varentropy_tokens=winner["high_varentropy_tokens"],
            phase_quadrant=primary["phase_quadrant"],
            resamples_triggered=resamples_triggered,
            branches_evaluated=len(branches),
            perplexity=winner["perplexity"],
            branch_details=[
                {
                    "temperature": b["temperature"],
                    "phase_quadrant": b["phase_quadrant"],
                    "perplexity": b["perplexity"],
                    "mean_entropy": b["mean_entropy"],
                    "mean_varentropy": b["mean_varentropy"],
                    "high_varentropy_tokens": b["high_varentropy_tokens"],
                    "consistency_score": b.get("consistency_score", 1.0),
                    "selection_score": b.get("selection_score", 0.0),
                }
                for b in branches
            ],
        )


# ---------------------------------------------------------------------------
# 2. LEAP Principle Extractor (Trajectory + Counterexample Distillation)
# ---------------------------------------------------------------------------

@dataclass
class LEAPExtractionResult:
    """Distilled low-level and high-level algorithmic principles from LEAP."""

    low_level_principles: List[str]
    high_level_principles: List[str]
    principles_block: str
    trajectories_harvested: int
    wins_count: int
    failures_count: int
    counterexamples_count: int

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


class LEAPPrincipleExtractor:
    """
    OptiLLM-inspired Learning from Mistakes (LEAP) distiller adapted for code optimization.
    Harvests win/fail trajectories from `_trajectory_memory.json` and optional
    `AccumulatedConstraintSynthesizer` counterexamples, emitting compact
    `<LEAP_PRINCIPLES>...</LEAP_PRINCIPLES>` guidance blocks.
    """

    # Canonical bug-avoidance principles grounded in code-evolution failure modes
    BUILTIN_PITFALL_PRINCIPLES: Dict[str, Tuple[str, str]] = {
        "off_by_one": (
            "OFF_BY_ONE",
            "Verify inclusive vs exclusive loop/range boundaries (`range(n)` vs `range(1, n+1)`), "
            "and explicitly test `n=0`, `n=1`, negative inputs, and empty collections.",
        ),
        "allocation_thrashing": (
            "ALLOC_THRASH",
            "Avoid temporary list-comprehension allocation thrashing inside hot paths; prefer "
            "generators, in-place scalar accumulators, or preallocated buffers to cut RSS/page-faults.",
        ),
        "endl_flush": (
            "IO_FLUSH",
            "In C/C++ never flush streams per iteration with `std::endl`; emit `'\\n'` with buffered "
            "I/O (`ios::sync_with_stdio(false)`) and in Python avoid unbuffered per-element prints.",
        ),
        "overhead_regression": (
            "OVERHEAD_GUARD",
            "Do not replace simple O(N) Python loops with heavy module imports or wrapper allocations "
            "when import/setup latency outweighs compute gains (prevents <1.0x speedup regressions).",
        ),
    }

    def __init__(
        self,
        trajectory_path: str = DEFAULT_TRAJECTORY_PATH,
        decoder: Optional[LiveLogprobEntropyDecoder] = None,
    ):
        self.trajectory_path = trajectory_path
        self.decoder = decoder

    def load_trajectories(self) -> List[Dict[str, Any]]:
        if not self.trajectory_path or not os.path.exists(self.trajectory_path):
            return []
        try:
            with open(self.trajectory_path, "r", encoding="utf-8") as f:
                data = json.load(f)
            if isinstance(data, list):
                return data
            if isinstance(data, dict) and isinstance(data.get("records"), list):
                return data["records"]
            return []
        except Exception:
            return []

    @staticmethod
    def _extract_synthesizer_items(constraint_synthesizer: Any) -> Tuple[List[Dict[str, Any]], List[str]]:
        if constraint_synthesizer is None:
            return [], []
        vectors = list(getattr(constraint_synthesizer, "accumulated_test_vectors", []) or [])
        clauses = list(getattr(constraint_synthesizer, "z3_exclusion_clauses", []) or [])
        return vectors, clauses

    def harvest_trajectories(
        self,
        lang: Optional[str] = None,
        constraint_synthesizer: Any = None,
    ) -> Dict[str, Any]:
        records = self.load_trajectories()
        wins: List[Dict[str, Any]] = []
        fails: List[Dict[str, Any]] = []

        lang_norm = lang.lower() if lang else None
        for rec in records:
            if not isinstance(rec, dict):
                continue
            r_lang = str(rec.get("lang", "python")).lower()
            if lang_norm and r_lang != lang_norm:
                continue
            outcome = str(rec.get("outcome", "")).lower()
            speedup = float(rec.get("speedup", 0.0) or 0.0)
            err = str(rec.get("error_pattern", "") or "").strip()
            if outcome == "fail" or (not outcome and (err or speedup < 1.0)):
                fails.append(rec)
            else:
                wins.append(rec)

        cex_vectors, z3_clauses = self._extract_synthesizer_items(constraint_synthesizer)
        return {
            "total": len(wins) + len(fails),
            "wins": wins,
            "fails": fails,
            "counterexamples": cex_vectors,
            "z3_clauses": z3_clauses,
        }

    def extract_principles(
        self,
        lang: Optional[str] = "python",
        tags: Optional[Sequence[str]] = None,
        constraint_synthesizer: Any = None,
        max_principles: int = 8,
        use_llm: bool = False,
    ) -> LEAPExtractionResult:
        harvested = self.harvest_trajectories(lang=lang, constraint_synthesizer=constraint_synthesizer)
        wins = harvested["wins"]
        fails = harvested["fails"]
        cex_vectors = harvested["counterexamples"]
        z3_clauses = harvested["z3_clauses"]
        query_tags = set(tags or [])

        low_level: List[str] = []
        seen_low: set[str] = set()
        seen_bodies: set[str] = set()

        def _add_low(rule: str, body_key: Optional[str] = None) -> None:
            clean = re.sub(r"\s+", " ", rule).strip()
            bkey = re.sub(r"\s+", " ", (body_key or clean)).strip().lower()
            if clean and clean not in seen_low and bkey not in seen_bodies:
                seen_low.add(clean)
                seen_bodies.add(bkey)
                low_level.append(clean)

        # 1. Distill from concrete failure trajectories in _trajectory_memory.json
        for rec in fails:
            sig = rec.get("signature_key", "unknown")
            strat = str(rec.get("strategy", "")).split(":")[0].strip()
            err = str(rec.get("error_pattern", "")).strip()
            cex = rec.get("counterexample")
            if "0.96x" in err or "Speedup: 0." in err or "custo = import" in err:
                body = "avoid heavy import/wrapper overhead on small kernels."
                _add_low(
                    f"[FAIL {sig}] {strat} caused latency regression ({err[:95]}); {body}",
                    body_key=body,
                )
            elif err:
                cex_note = f" cex={cex}" if cex else ""
                _add_low(f"[FAIL {sig}] Guard against {strat}: {err[:110]}{cex_note}.")

        # 2. Distill from AccumulatedConstraintSynthesizer counterexamples & Z3 clauses
        for entry in cex_vectors[:2]:
            src = entry.get("source", "Z3")
            vec = entry.get("vector", {})
            detail = str(entry.get("detail", "")).strip()
            _add_low(
                f"[CEX {src}] Never regress on counterexample {vec}"
                + (f" ({detail[:80]})" if detail else "")
                + "."
            )
        for clause in z3_clauses[:1]:
            _add_low(f"[Z3_INVARIANT] Enforce formal exclusion: {clause[:110]}.")

        # 3. Ensure canonical low-level bug-avoidance principles are always represented
        for _, (label, desc) in self.BUILTIN_PITFALL_PRINCIPLES.items():
            if label in ("OFF_BY_ONE", "ALLOC_THRASH", "IO_FLUSH"):
                _add_low(f"[{label}] {desc}", body_key=desc)

        # 4. Distill from top unique winning trajectories (sorted by tag overlap + speedup)
        def _win_rank(r: Dict[str, Any]) -> Tuple[int, float]:
            r_tags = set(r.get("tags") or [])
            return (len(query_tags & r_tags), float(r.get("speedup", 1.0) or 1.0))

        for rec in sorted(wins, key=_win_rank, reverse=True):
            sig = rec.get("signature_key", "unknown")
            sp = float(rec.get("speedup", 1.0) or 1.0)
            strat = str(rec.get("strategy", ""))
            hint = str(rec.get("repair_hint", ""))
            if "closed_form" in strat or "Estratégia B" in strat or "2^N" in hint:
                body = "Prefer closed-form math or O(N) iterative DP over exponential recursion."
                _add_low(f"[WIN {sig} {sp:.1f}x] {body}", body_key=body)
            elif "Minimalismo de Memória" in strat or "heap" in strat.lower():
                body = "Minimize heap allocations: use local registers, generators, and in-place state."
                _add_low(f"[WIN {sig} {sp:.1f}x] {body}", body_key=body)
            elif "invariant_sorted_in_loop" in sig or "invariant_sorted_in_loop" in (rec.get("tags") or []):
                body = "Hoist loop-invariant sorting/calls outside loops."
                _add_low(f"[WIN {sig} {sp:.1f}x] {body}", body_key=body)
            else:
                summary = (hint or strat)[:100]
                _add_low(f"[WIN {sig} {sp:.1f}x] Apply proven pattern: {summary}.", body_key=summary)

        for _, (label, desc) in self.BUILTIN_PITFALL_PRINCIPLES.items():
            _add_low(f"[{label}] {desc}", body_key=desc)

        # 5. Synthesize compact high-level principles
        high_level = self._synthesize_high_level(
            wins=wins,
            fails=fails,
            cex_count=len(cex_vectors),
            low_level=low_level,
            max_principles=max_principles,
            use_llm=use_llm,
        )

        block = self.format_principles_block(low_level[:max_principles], high_level[:max_principles])
        return LEAPExtractionResult(
            low_level_principles=low_level[:max_principles],
            high_level_principles=high_level[:max_principles],
            principles_block=block,
            trajectories_harvested=harvested["total"],
            wins_count=len(wins),
            failures_count=len(fails),
            counterexamples_count=len(cex_vectors),
        )

    def _synthesize_high_level(
        self,
        wins: List[Dict[str, Any]],
        fails: List[Dict[str, Any]],
        cex_count: int,
        low_level: List[str],
        max_principles: int,
        use_llm: bool,
    ) -> List[str]:
        high_level: List[str] = []

        if wins:
            best = max(wins, key=lambda r: float(r.get("speedup", 1.0) or 1.0))
            high_level.append(
                f"1. Algorithmic Reduction First: prioritize closed-form / O(1)-O(N) reductions "
                f"(proven up to {float(best.get('speedup', 1.0)):.1f}x across {len(wins)} winning trajectories) "
                f"before micro-optimizations."
            )
        else:
            high_level.append(
                "1. Algorithmic Reduction First: eliminate redundant asymptotic work and nested invariants before tuning constants."
            )

        high_level.append(
            "2. Zero-Allocation Discipline: avoid list-comprehension allocation thrashing in Python "
            "and slow `std::endl` stream flushes in C++; prefer streaming generators, `'\\n'`, and local registers."
        )
        high_level.append(
            "3. Boundary & Off-by-One Safety: verify `n <= 0`, `n == 1`, empty/duplicate collections, "
            "and inclusive/exclusive loop bounds (`range(n)` vs `range(1, n+1)`)."
        )
        if fails or cex_count:
            high_level.append(
                f"4. Regression & Overhead Shield ({len(fails)} failed runs, {cex_count} counterexamples): "
                f"reject wrappers whose import/setup cost exceeds kernel gains and assert every prior counterexample."
            )

        if use_llm and self.decoder is not None and low_level:
            try:
                prompt = (
                    "Distill 2 concise numbered algorithmic rules (<=20 words each) from these signals:\n"
                    + "\n".join(f"- {p}" for p in low_level[:6])
                )
                res = self.decoder.decode(prompt, temperature=0.1, max_tokens=96)
                for line in res.content.splitlines():
                    clean = line.strip()
                    if clean and len(high_level) < max_principles and clean not in high_level:
                        high_level.append(clean)
            except Exception:
                pass

        return high_level[:max_principles]

    @staticmethod
    def format_principles_block(
        low_level: Sequence[str],
        high_level: Sequence[str],
    ) -> str:
        lines: List[str] = ["<LEAP_PRINCIPLES>", "[HIGH_LEVEL]"]
        lines.extend(f"- {p}" for p in high_level)
        lines.append("[LOW_LEVEL]")
        lines.extend(f"- {p}" for p in low_level)
        lines.append("</LEAP_PRINCIPLES>")
        return "\n".join(lines)

    def inject_into_prompt(
        self,
        prompt: str,
        lang: Optional[str] = "python",
        tags: Optional[Sequence[str]] = None,
        constraint_synthesizer: Any = None,
    ) -> str:
        res = self.extract_principles(
            lang=lang,
            tags=tags,
            constraint_synthesizer=constraint_synthesizer,
        )
        return f"{res.principles_block}\n\n{prompt}"


# ---------------------------------------------------------------------------
# 3. PVG Adversarial Co-Evolution Prover
# ---------------------------------------------------------------------------

class AdversarialCoevolutionProver:
    """
    Prover-Verifier Game (PVG) + Co-Evolution for Python equivalence verification.

    Given `base_code` and `cand_code`:
      1. Analyzes parameter signatures, type hints, AST usage patterns, and numeric
         constants to craft a hostile seed suite (edge ints, negative bounds,
         boundary off-by-ones `C-1, C, C+1`, empty/single/duplicate/reversed collections).
      2. Co-evolves additional mutated adversarial inputs across rounds (`rounds`).
      3. Generates sneaky AST mutants of `base_code` (off-by-one loop/bounds,
         comparator flips, zero-edge bypasses, constant perturbations) and measures
         how many sneaky mutants the co-evolved suite catches (`sneaky_mutants_caught`).
      4. Returns `{passed, inputs_tested, adversarial_counterexamples,
         sneaky_mutants_caught, robustness_score}`.
    """

    EDGE_INTS: Tuple[int, ...] = (0, 1, -1, 2, -2, 3, -3, 4, 5, 7, 8, 10, 11, 15, 16, 17, 31, 32, 64, -64)
    EDGE_FLOATS: Tuple[float, ...] = (0.0, -0.0, 1.0, -1.0, 0.5, -0.5, 1e-6, -1e-6, 3.5)
    EDGE_LISTS: Tuple[List[int], ...] = (
        [],
        [0],
        [1],
        [-1],
        [0, 0],
        [1, 1],
        [1, 1, 1],
        [1, 2, 1],
        [-5, -1, 0, 0, 1, 5],
        [3, 1, 2, 1, 3],
        list(range(12)),
        list(range(11, -1, -1)),
    )
    EDGE_STRS: Tuple[str, ...] = ("", " ", "a", "aa", "ab", "aba", "abba", "abc123", "000")
    EDGE_GRIDS: Tuple[List[List[int]], ...] = (
        [],
        [[]],
        [[0]],
        [[1, 2], [3, 4]],
        [[-1, 0], [0, 1]],
    )

    def __init__(self, seed: int = 1337):
        self.rng = random.Random(seed)

    @staticmethod
    def _resolve_target_fn(tree: ast.Module, func_name: Optional[str]) -> Optional[ast.FunctionDef]:
        for node in tree.body:
            if isinstance(node, ast.FunctionDef):
                if func_name and node.name == func_name:
                    return node
                if not func_name and node.name in ("run_benchmark", "solve"):
                    return node
        for node in tree.body:
            if isinstance(node, ast.FunctionDef):
                return node
        return None

    @staticmethod
    def _extract_ast_constants(tree: ast.AST) -> List[int]:
        consts: List[int] = []
        seen: set[int] = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Constant) and isinstance(node.value, int) and not isinstance(node.value, bool):
                val = int(node.value)
                if -500 <= val <= 500 and val not in seen:
                    seen.add(val)
                    consts.append(val)
            elif (
                isinstance(node, ast.UnaryOp)
                and isinstance(node.op, ast.USub)
                and isinstance(node.operand, ast.Constant)
                and isinstance(node.operand.value, int)
            ):
                val = -int(node.operand.value)
                if -500 <= val <= 500 and val not in seen:
                    seen.add(val)
                    consts.append(val)
        return consts

    @staticmethod
    def _infer_param_kinds(fn_node: ast.FunctionDef) -> List[str]:
        """Infers coarse input types ('int', 'float', 'list', 'str', 'grid', 'any') per parameter."""
        args = fn_node.args.args
        kinds: List[str] = []

        # Collect usage cues from function body
        subscripted: set[str] = set()
        iterated: set[str] = set()
        str_used: set[str] = set()
        int_used: set[str] = set()

        for node in ast.walk(fn_node):
            if isinstance(node, ast.Subscript) and isinstance(node.value, ast.Name):
                subscripted.add(node.value.id)
            if isinstance(node, ast.For) and isinstance(node.iter, ast.Name):
                iterated.add(node.iter.id)
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
                if node.func.id == "len" and node.args and isinstance(node.args[0], ast.Name):
                    subscripted.add(node.args[0].id)
                if node.func.id == "range":
                    for a in node.args:
                        if isinstance(a, ast.Name):
                            int_used.add(a.id)
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
                if isinstance(node.func.value, ast.Name) and node.func.attr in ("split", "strip", "lower", "upper", "replace"):
                    str_used.add(node.func.value.id)

        for arg in args:
            ann_str = ast.unparse(arg.annotation).lower() if arg.annotation is not None else ""
            name = arg.arg.lower()
            if "list[list" in ann_str or "matrix" in name or "grid" in name:
                kinds.append("grid")
            elif "list" in ann_str or "sequence" in ann_str or arg.arg in subscripted or arg.arg in iterated or name in ("arr", "nums", "items", "xs", "a", "b", "data", "lst"):
                if "str" in ann_str or name in ("s", "text", "word"):
                    kinds.append("str")
                else:
                    kinds.append("list")
            elif "str" in ann_str or arg.arg in str_used or name in ("s", "text", "word", "pattern"):
                kinds.append("str")
            elif "float" in ann_str:
                kinds.append("float")
            elif "int" in ann_str or "bool" in ann_str or arg.arg in int_used or name in ("n", "k", "m", "x", "y", "idx", "count", "limit", "target"):
                kinds.append("int")
            else:
                kinds.append("any")
        return kinds

    def _build_hostile_pool(self, kinds: List[str], boundary_consts: List[int]) -> List[Tuple[Any, ...]]:
        """Builds initial adversarial inputs covering edges, negatives, duplicates, and C±1."""
        boundary_ints: List[int] = list(self.EDGE_INTS)
        for c in boundary_consts:
            for delta in (-1, 0, 1):
                for candidate in (c + delta, -(c + delta)):
                    if candidate not in boundary_ints:
                        boundary_ints.append(candidate)

        def _pool_for_kind(k: str) -> List[Any]:
            if k == "int":
                return boundary_ints
            if k == "float":
                return list(self.EDGE_FLOATS) + [float(x) for x in boundary_ints[:8]]
            if k == "list":
                return list(self.EDGE_LISTS)
            if k == "str":
                return list(self.EDGE_STRS)
            if k == "grid":
                return list(self.EDGE_GRIDS)
            # "any": mix ints, lists, strings
            return list(boundary_ints[:14]) + list(self.EDGE_LISTS[:8]) + list(self.EDGE_STRS[:5])

        if not kinds:
            return []

        if len(kinds) == 1:
            return [(v,) for v in _pool_for_kind(kinds[0])]

        if len(kinds) == 2:
            p0 = _pool_for_kind(kinds[0])
            p1 = _pool_for_kind(kinds[1])
            cases: List[Tuple[Any, ...]] = []
            seen: set[str] = set()
            for a in p0[:12]:
                for b in p1[:10]:
                    key = repr((a, b))
                    if key not in seen:
                        seen.add(key)
                        cases.append((a, b))
            # Ensure critical edge pairs (0,0), (-1,0), ([],0)
            for idx in range(min(len(p0), len(p1))):
                pair = (p0[idx], p1[idx])
                key = repr(pair)
                if key not in seen:
                    seen.add(key)
                    cases.append(pair)
            return cases

        # >= 3 args
        pools = [_pool_for_kind(k) for k in kinds]
        cases = []
        seen = set()
        max_len = max(len(p) for p in pools)
        for i in range(min(36, max_len)):
            tup = tuple(p[i % len(p)] for p in pools)
            key = repr(tup)
            if key not in seen:
                seen.add(key)
                cases.append(tup)
        for _ in range(24):
            tup = tuple(self.rng.choice(p) for p in pools)
            key = repr(tup)
            if key not in seen:
                seen.add(key)
                cases.append(tup)
        return cases

    def _evolve_adversarial_inputs(
        self,
        seed_cases: List[Tuple[Any, ...]],
        kinds: List[str],
        boundary_consts: List[int],
        count: int = 24,
    ) -> List[Tuple[Any, ...]]:
        """Co-evolves new hostile inputs by mutating seed vectors (off-by-one, duplicates, sign flips)."""
        if not seed_cases or not kinds:
            return []

        existing = {repr(c) for c in seed_cases}
        evolved: List[Tuple[Any, ...]] = []

        def _mutate_val(val: Any, kind: str) -> Any:
            if isinstance(val, int) and not isinstance(val, bool):
                op = self.rng.choice(("inc", "dec", "neg", "double", "near_const"))
                if op == "inc":
                    return val + 1
                if op == "dec":
                    return val - 1
                if op == "neg":
                    return -val
                if op == "double":
                    return max(-500, min(500, val * 2))
                if boundary_consts:
                    c = self.rng.choice(boundary_consts)
                    return c + self.rng.choice((-1, 0, 1))
                return val + self.rng.choice((-2, -1, 1, 2))
            if isinstance(val, float):
                return val + self.rng.choice((-1.0, -0.5, 0.5, 1.0))
            if isinstance(val, list):
                if val and isinstance(val[0], list):
                    cp = copy.deepcopy(val)
                    if cp:
                        cp.append(copy.deepcopy(cp[0]))
                    return cp
                cp = list(val)
                op = self.rng.choice(("dup", "neg_elem", "reverse", "append_zero", "pop"))
                if op == "dup" and cp:
                    cp.append(cp[0])
                elif op == "neg_elem" and cp and isinstance(cp[0], int):
                    cp[0] = -cp[0]
                elif op == "reverse":
                    cp.reverse()
                elif op == "append_zero":
                    cp.append(0)
                elif op == "pop" and cp:
                    cp.pop()
                return cp
            if isinstance(val, str):
                op = self.rng.choice(("dup", "rev", "prefix_space", "slice"))
                if op == "dup":
                    return val + val
                if op == "rev":
                    return val[::-1]
                if op == "prefix_space":
                    return " " + val
                return val[:-1] if val else "a"
            return val

        attempts = 0
        while len(evolved) < count and attempts < count * 6:
            attempts += 1
            parent = self.rng.choice(seed_cases)
            mutated = tuple(_mutate_val(v, k) for v, k in zip(parent, kinds))
            key = repr(mutated)
            if key not in existing:
                existing.add(key)
                evolved.append(mutated)
        return evolved

    @staticmethod
    def _generate_sneaky_mutants(base_code: str, fn_name: str) -> List[Tuple[str, str]]:
        """
        Generates subtle (sneaky) AST mutants of `base_code` to test whether the
        adversarial verifier suite can catch off-by-one, sign, comparator, and zero-edge bugs.
        """
        try:
            tree = ast.parse(base_code)
        except SyntaxError:
            return []

        mutants: List[Tuple[str, str]] = []
        seen_src: set[str] = {base_code.strip()}

        def _record(label: str, mut_tree: ast.AST) -> None:
            try:
                ast.fix_missing_locations(mut_tree)
                src = ast.unparse(mut_tree)
                if src.strip() not in seen_src:
                    seen_src.add(src.strip())
                    mutants.append((label, src))
            except Exception:
                pass

        # Mutant family 1: comparator flips (< <-> <=, > <-> >=, == <-> !=)
        comp_map = {
            ast.Lt: ast.LtE,
            ast.LtE: ast.Lt,
            ast.Gt: ast.GtE,
            ast.GtE: ast.Gt,
            ast.Eq: ast.NotEq,
        }
        for idx, node in enumerate(ast.walk(tree)):
            if isinstance(node, ast.Compare):
                for op_i, op in enumerate(node.ops):
                    if type(op) in comp_map:
                        t2 = copy.deepcopy(tree)
                        target_nodes = [n for n in ast.walk(t2) if isinstance(n, ast.Compare)]
                        # match by occurrence index among Compare nodes
                        comp_idx = sum(1 for n in list(ast.walk(tree))[:idx + 1] if isinstance(n, ast.Compare)) - 1
                        if 0 <= comp_idx < len(target_nodes):
                            target_nodes[comp_idx].ops[op_i] = comp_map[type(op)]()
                            _record(f"boundary_cmp_{type(op).__name__}", t2)
                            break
                if len(mutants) >= 3:
                    break

        # Mutant family 2: off-by-one in range(...) or integer BinOp (+/- 1)
        class _RangeOffByOne(ast.NodeTransformer):
            def __init__(self, target_idx: int):
                self.target_idx = target_idx
                self.seen = 0
                self.mutated = False

            def visit_Call(self, node: ast.Call) -> ast.AST:
                self.generic_visit(node)
                if isinstance(node.func, ast.Name) and node.func.id == "range" and node.args:
                    if self.seen == self.target_idx and not self.mutated:
                        self.mutated = True
                        stop_idx = 1 if len(node.args) >= 2 else 0
                        node.args[stop_idx] = ast.BinOp(
                            left=node.args[stop_idx],
                            op=ast.Sub(),
                            right=ast.Constant(value=1),
                        )
                    self.seen += 1
                return node

        range_count = sum(
            1 for n in ast.walk(tree)
            if isinstance(n, ast.Call) and isinstance(n.func, ast.Name) and n.func.id == "range"
        )
        for r_idx in range(min(2, range_count)):
            t2 = copy.deepcopy(tree)
            tr = _RangeOffByOne(r_idx)
            t2 = tr.visit(t2)
            if tr.mutated:
                _record(f"range_off_by_one_{r_idx}", t2)

        # Mutant family 3: zero-edge sneaky bypass injected into target function
        t_zero = copy.deepcopy(tree)
        fn_z = AdversarialCoevolutionProver._resolve_target_fn(t_zero, fn_name)
        if fn_z is not None and fn_z.args.args:
            first_arg = fn_z.args.args[0].arg
            sneaky_guard = ast.If(
                test=ast.Compare(
                    left=ast.Name(id=first_arg, ctx=ast.Load()),
                    ops=[ast.Eq()],
                    comparators=[ast.Constant(value=0)],
                ),
                body=[ast.Return(value=ast.Constant(value=-999991))],
                orelse=[],
            )
            fn_z.body.insert(0, sneaky_guard)
            _record("sneaky_zero_edge_bypass", t_zero)

        # Mutant family 4: negative/empty sneaky bypass
        t_neg = copy.deepcopy(tree)
        fn_n = AdversarialCoevolutionProver._resolve_target_fn(t_neg, fn_name)
        if fn_n is not None and fn_n.args.args:
            first_arg = fn_n.args.args[0].arg
            neg_guard = ast.If(
                test=ast.BoolOp(
                    op=ast.Or(),
                    values=[
                        ast.Compare(
                            left=ast.Name(id=first_arg, ctx=ast.Load()),
                            ops=[ast.Eq()],
                            comparators=[ast.List(elts=[], ctx=ast.Load())],
                        ),
                        ast.Compare(
                            left=ast.Name(id=first_arg, ctx=ast.Load()),
                            ops=[ast.Eq()],
                            comparators=[ast.Constant(value=-1)],
                        ),
                    ],
                ),
                body=[ast.Return(value=ast.Constant(value=-888881))],
                orelse=[],
            )
            fn_n.body.insert(0, neg_guard)
            _record("sneaky_neg_empty_bypass", t_neg)

        # Mutant family 5: return value +/- 1 perturbation
        t_ret = copy.deepcopy(tree)
        fn_r = AdversarialCoevolutionProver._resolve_target_fn(t_ret, fn_name)
        if fn_r is not None:
            mutated_ret = False
            for node in ast.walk(fn_r):
                if isinstance(node, ast.Return) and isinstance(node.value, ast.Constant) and isinstance(node.value.value, int) and not isinstance(node.value.value, bool):
                    node.value = ast.Constant(value=node.value.value + 1)
                    mutated_ret = True
                    break
            if mutated_ret:
                _record("sneaky_return_const_shift", t_ret)

        return mutants[:8]

    @staticmethod
    def _run_subprocess_eval(
        base_code: str,
        cand_code: str,
        fn_name: str,
        cases: List[Tuple[Any, ...]],
        mutants: List[Tuple[str, str]],
        zero_arg_pairs: Optional[List[Tuple[int, str, str]]] = None,
        timeout_s: float = 10.0,
    ) -> Dict[str, Any]:
        driver = (
            "import copy, json, math\n"
            f"BASE_SRC = {base_code!r}\n"
            f"CAND_SRC = {cand_code!r}\n"
            f"FN = {fn_name!r}\n"
            f"CASES = {cases!r}\n"
            f"MUTANTS = {mutants!r}\n"
            f"ZERO_PAIRS = {zero_arg_pairs!r}\n"
            "def _eq(a, b):\n"
            "    if type(a) is bool or type(b) is bool:\n"
            "        return (type(a) is type(b)) and (a == b)\n"
            "    if isinstance(a, float) and isinstance(b, float):\n"
            "        if math.isnan(a) and math.isnan(b): return True\n"
            "        return math.isclose(a, b, rel_tol=1e-9, abs_tol=1e-9)\n"
            "    return a == b\n"
            "ns_b, ns_c = {}, {}\n"
            "exec(BASE_SRC, ns_b)\n"
            "exec(CAND_SRC, ns_c)\n"
            "fb, fc = ns_b.get(FN), ns_c.get(FN)\n"
            "if fb is None or fc is None:\n"
            "    print(json.dumps({'error': f'missing function {FN}'}))\n"
            "    raise SystemExit(0)\n"
            "valid_cases = []\n"
            "cex = []\n"
            "tested = 0\n"
            "if ZERO_PAIRS is not None:\n"
            "    for ev, b_src, c_src in ZERO_PAIRS:\n"
            "        nb, nc = {}, {}\n"
            "        try:\n"
            "            exec(b_src, nb)\n"
            "            rb = nb[FN]()\n"
            "        except Exception:\n"
            "            continue\n"
            "        tested += 1\n"
            "        valid_cases.append((ev, b_src, rb))\n"
            "        try:\n"
            "            exec(c_src, nc)\n"
            "            rc = nc[FN]()\n"
            "        except Exception as e:\n"
            "            cex.append({'mutated_const': ev, 'error': str(e)})\n"
            "            continue\n"
            "        if not _eq(rb, rc):\n"
            "            cex.append({'mutated_const': ev, 'expected': repr(rb)[:80], 'got': repr(rc)[:80]})\n"
            "else:\n"
            "    for args in CASES:\n"
            "        try:\n"
            "            rb = fb(*[copy.deepcopy(a) for a in args])\n"
            "        except Exception:\n"
            "            continue\n"
            "        tested += 1\n"
            "        valid_cases.append((args, rb))\n"
            "        try:\n"
            "            rc = fc(*[copy.deepcopy(a) for a in args])\n"
            "        except Exception as e:\n"
            "            cex.append({'args': repr(args)[:100], 'error': str(e)})\n"
            "            continue\n"
            "        if not _eq(rb, rc):\n"
            "            cex.append({'args': repr(args)[:100], 'expected': repr(rb)[:80], 'got': repr(rc)[:80]})\n"
            "mutants_caught = 0\n"
            "mutant_report = []\n"
            "if ZERO_PAIRS is None:\n"
            "    for label, m_src in MUTANTS:\n"
            "        nm = {}\n"
            "        try:\n"
            "            exec(m_src, nm)\n"
            "            fm = nm.get(FN)\n"
            "        except Exception:\n"
            "            mutants_caught += 1\n"
            "            mutant_report.append({'label': label, 'caught': True, 'reason': 'exec_error'})\n"
            "            continue\n"
            "        caught = False\n"
            "        for args, rb in valid_cases:\n"
            "            try:\n"
            "                rm = fm(*[copy.deepcopy(a) for a in args])\n"
            "                if not _eq(rb, rm):\n"
            "                    caught = True\n"
            "                    break\n"
            "            except Exception:\n"
            "                caught = True\n"
            "                break\n"
            "        if caught:\n"
            "            mutants_caught += 1\n"
            "        mutant_report.append({'label': label, 'caught': caught})\n"
            "print(json.dumps({\n"
            "    'tested': tested,\n"
            "    'cex': cex[:10],\n"
            "    'cex_total': len(cex),\n"
            "    'mutants_caught': mutants_caught,\n"
            "    'mutants_total': len(MUTANTS) if ZERO_PAIRS is None else 0,\n"
            "    'mutant_report': mutant_report,\n"
            "}))\n"
        )

        scratch_dir = os.path.join(os.path.dirname(os.path.abspath(__file__)), ".scratch")
        os.makedirs(scratch_dir, exist_ok=True)
        path = None
        try:
            with tempfile.NamedTemporaryFile(
                "w", suffix=".py", dir=scratch_dir, delete=False, encoding="utf-8"
            ) as tmp:
                tmp.write(driver)
                path = tmp.name
            proc = subprocess.run(
                [sys.executable, path],
                capture_output=True,
                text=True,
                timeout=timeout_s,
            )
            if proc.returncode != 0 or not proc.stdout.strip():
                return {
                    "error": f"subprocess failed (rc={proc.returncode}): {proc.stderr[:160]}",
                    "tested": 0,
                    "cex": [],
                    "cex_total": 0,
                    "mutants_caught": 0,
                    "mutants_total": len(mutants),
                }
            return json.loads(proc.stdout.strip().splitlines()[-1])
        except Exception as e:
            return {
                "error": str(e),
                "tested": 0,
                "cex": [],
                "cex_total": 0,
                "mutants_caught": 0,
                "mutants_total": len(mutants),
            }
        finally:
            if path and os.path.exists(path):
                try:
                    os.remove(path)
                except OSError:
                    pass

    def prove_equivalence(
        self,
        base_code: str,
        cand_code: str,
        func_name: Optional[str] = None,
        helper_sources: str = "",
        rounds: int = 3,
        timeout_s: float = 10.0,
    ) -> Dict[str, Any]:
        """
        Co-evolves adversarial inputs and sneaky mutant probes to test semantic equivalence
        between `base_code` and `cand_code`.

        Returns:
            {passed, inputs_tested, adversarial_counterexamples, sneaky_mutants_caught, robustness_score}
        """
        full_base = (helper_sources + "\n\n" + base_code) if helper_sources else base_code
        full_cand = (helper_sources + "\n\n" + cand_code) if helper_sources else cand_code

        try:
            b_tree = ast.parse(full_base)
            c_tree = ast.parse(full_cand)
        except SyntaxError as e:
            return {
                "passed": False,
                "inputs_tested": 0,
                "adversarial_counterexamples": [{"syntax_error": str(e)}],
                "sneaky_mutants_caught": 0,
                "robustness_score": 0.0,
            }

        target_fn = self._resolve_target_fn(b_tree, func_name)
        if target_fn is None:
            return {
                "passed": False,
                "inputs_tested": 0,
                "adversarial_counterexamples": [{"error": "no target function found"}],
                "sneaky_mutants_caught": 0,
                "robustness_score": 0.0,
            }

        fn_name = target_fn.name
        kinds = self._infer_param_kinds(target_fn)
        consts = list(
            dict.fromkeys(
                self._extract_ast_constants(b_tree) + self._extract_ast_constants(c_tree)
            )
        )

        # Handle zero-argument benchmark functions via constant-mutation co-evolution
        if not kinds:
            shared = [
                lit for lit in dict.fromkeys(re.findall(r"\b\d{2,}\b", full_base))
                if re.search(rf"\b{re.escape(lit)}\b", full_cand)
            ]
            if not shared:
                res = self._run_subprocess_eval(
                    full_base, full_cand, fn_name, [], [], zero_arg_pairs=[(0, full_base, full_cand)], timeout_s=timeout_s
                )
            else:
                lit = shared[0]
                pairs = [
                    (
                        ev,
                        re.sub(rf"\b{re.escape(lit)}\b", str(ev), full_base),
                        re.sub(rf"\b{re.escape(lit)}\b", str(ev), full_cand),
                    )
                    for ev in (0, 1, 2, 3, 5, 11, 16, 29)
                ]
                res = self._run_subprocess_eval(
                    full_base, full_cand, fn_name, [], [], zero_arg_pairs=pairs, timeout_s=timeout_s
                )
            tested = int(res.get("tested", 0))
            cex = list(res.get("cex", []))
            passed = (len(cex) == 0) and (tested > 0) and ("error" not in res)
            score = round(min(1.0, tested / 8.0) if passed else 0.0, 4)
            return {
                "passed": passed,
                "inputs_tested": tested,
                "adversarial_counterexamples": cex,
                "sneaky_mutants_caught": 0,
                "robustness_score": score,
            }

        # Multi-round co-evolution of hostile inputs + sneaky AST mutants
        seed_cases = self._build_hostile_pool(kinds, consts)
        all_cases: List[Tuple[Any, ...]] = list(seed_cases)
        for _ in range(max(1, int(rounds))):
            evolved = self._evolve_adversarial_inputs(all_cases, kinds, consts, count=16)
            all_cases.extend(evolved)

        mutants = self._generate_sneaky_mutants(full_base, fn_name)
        res = self._run_subprocess_eval(
            full_base,
            full_cand,
            fn_name,
            all_cases,
            mutants,
            timeout_s=timeout_s,
        )

        if "error" in res:
            return {
                "passed": False,
                "inputs_tested": 0,
                "adversarial_counterexamples": [{"error": res["error"]}],
                "sneaky_mutants_caught": 0,
                "robustness_score": 0.0,
            }

        tested = int(res.get("tested", 0))
        cex = list(res.get("cex", []))
        cex_total = int(res.get("cex_total", len(cex)))
        mutants_caught = int(res.get("mutants_caught", 0))
        mutants_total = int(res.get("mutants_total", len(mutants)))

        passed = (cex_total == 0) and (tested > 0)
        coverage_factor = min(1.0, tested / 20.0)
        mutant_kill_rate = (mutants_caught / mutants_total) if mutants_total > 0 else 1.0

        if passed:
            robustness = 0.45 * coverage_factor + 0.55 * mutant_kill_rate
        else:
            pass_ratio = max(0.0, (tested - cex_total) / max(1, tested))
            robustness = 0.25 * pass_ratio

        return {
            "passed": passed,
            "inputs_tested": tested,
            "adversarial_counterexamples": cex,
            "sneaky_mutants_caught": mutants_caught,
            "robustness_score": round(robustness, 4),
        }


# ---------------------------------------------------------------------------
# 4. Standalone Self-Test
# ---------------------------------------------------------------------------

def _run_self_test() -> int:
    print("=== SOTA v5 Frontier 2: Cognitive Decoding, LEAP & PVG Self-Test ===")

    # 1. Live Logprob Entropy Decoding against local llama-server
    decoder = LiveLogprobEntropyDecoder(
        base_url=DEFAULT_LLM_URL,
        entropy_threshold=0.70,
        varentropy_threshold=0.25,
        best_of_k=3,
    )
    print(f"[1a] LiveLogprobEntropyDecoder connected (model={decoder.model})")

    det_res = decoder.decode(
        "Repeat verbatim: alpha beta gamma delta epsilon",
        temperature=0.0,
        max_tokens=24,
    )
    print(
        f"[1b] Deterministic prompt -> quadrant={det_res.phase_quadrant}, "
        f"mean_H={det_res.mean_entropy:.4f}, mean_V={det_res.mean_varentropy:.4f}, "
        f"max_V={det_res.max_varentropy:.4f}, high_V_toks={det_res.high_varentropy_tokens}, "
        f"resamples={det_res.resamples_triggered}, branches={det_res.branches_evaluated}, "
        f"tokens={det_res.tokens_used}"
    )
    assert det_res.tokens_used > 0, "Expected non-zero completion tokens from llama-server"

    spike_res = decoder.decode(
        "Guess a random 4-digit number and give a 10-word reason.",
        temperature=0.8,
        max_tokens=40,
    )
    print(
        f"[1c] High-uncertainty prompt -> quadrant={spike_res.phase_quadrant}, "
        f"mean_H={spike_res.mean_entropy:.4f}, mean_V={spike_res.mean_varentropy:.4f}, "
        f"max_V={spike_res.max_varentropy:.4f}, high_V_toks={spike_res.high_varentropy_tokens}, "
        f"resamples={spike_res.resamples_triggered}, branches={spike_res.branches_evaluated}, "
        f"tokens={spike_res.tokens_used}, content={spike_res.content[:60]!r}"
    )
    assert spike_res.tokens_used > 0
    assert spike_res.high_varentropy_tokens > 0 or spike_res.resamples_triggered >= 1, (
        "Expected varentropy branching activity on high-uncertainty prompt"
    )
    if spike_res.phase_quadrant in (decoder.Q3, decoder.Q4):
        assert spike_res.resamples_triggered == 1 and spike_res.branches_evaluated >= 3

    # 2. LEAP Principle Extractor from .scratch/_trajectory_memory.json
    synthesizer = None
    try:
        from autonomous_loop import AccumulatedConstraintSynthesizer
        synthesizer = AccumulatedConstraintSynthesizer()
        synthesizer.record_counterexample({"n": 0}, source="Z3", detail="zero-edge divergence")
    except Exception:
        pass

    leap = LEAPPrincipleExtractor(trajectory_path=DEFAULT_TRAJECTORY_PATH)
    leap_res = leap.extract_principles(
        lang="python",
        tags=["dp_overlapping_subproblems"],
        constraint_synthesizer=synthesizer,
    )
    print(
        f"[2] LEAPPrincipleExtractor -> harvested={leap_res.trajectories_harvested} "
        f"(wins={leap_res.wins_count}, fails={leap_res.failures_count}, cex={leap_res.counterexamples_count}), "
        f"low_level={len(leap_res.low_level_principles)}, high_level={len(leap_res.high_level_principles)}"
    )
    print(leap_res.principles_block)
    assert leap_res.trajectories_harvested >= 1, "Expected trajectories in _trajectory_memory.json"
    assert "<LEAP_PRINCIPLES>" in leap_res.principles_block
    assert "</LEAP_PRINCIPLES>" in leap_res.principles_block

    # 3. PVG AdversarialCoevolutionProver: catch subtle zero-edge/off-by-one bug & certify true equivalence
    base_fn = """
def count_even_up_to(n: int) -> int:
    if n < 0:
        return 0
    total = 0
    for i in range(0, n + 1):
        if i % 2 == 0:
            total += 1
    return total
""".strip()

    buggy_fn = """
def count_even_up_to(n: int) -> int:
    if n <= 0:
        return 0
    return (n // 2) + 1
""".strip()

    equiv_fn = """
def count_even_up_to(n: int) -> int:
    if n < 0:
        return 0
    return (n // 2) + 1
""".strip()

    prover = AdversarialCoevolutionProver()
    bug_res = prover.prove_equivalence(base_fn, buggy_fn)
    print(f"[3a] PVG on subtle zero-edge bug -> {bug_res}")
    assert bug_res["passed"] is False, "PVG should reject subtle n==0 bug"
    assert len(bug_res["adversarial_counterexamples"]) >= 1

    ok_res = prover.prove_equivalence(base_fn, equiv_fn)
    print(f"[3b] PVG on true equivalence -> {ok_res}")
    assert ok_res["passed"] is True, f"PVG should certify true equivalence: {ok_res}"
    assert ok_res["inputs_tested"] >= 15
    assert ok_res["sneaky_mutants_caught"] >= 2
    assert ok_res["robustness_score"] > 0.6

    print("=== ALL SELF-TESTS PASSED (EXIT 0) ===")
    return 0


if __name__ == "__main__":
    raise SystemExit(_run_self_test())
