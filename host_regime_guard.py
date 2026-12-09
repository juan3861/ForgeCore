#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
SOTA v7 — Pilar 2: Guarda de Regime Não-Circular (F0.5), Política Tri-Estado (RB-3)
e Homeostase com Histerese 3/1 + STOP Latched.

100% Python stdlib (zero dependências externas via ctypes Win32 / /proc fallback).
"""

from __future__ import annotations

import ctypes
import math
import os
import time
from typing import Any, Callable, Dict, Optional, Tuple


class _FILETIME(ctypes.Structure):
    _fields_ = [("dwLowDateTime", ctypes.c_uint32), ("dwHighDateTime", ctypes.c_uint32)]


class _MEMORYSTATUSEX(ctypes.Structure):
    _fields_ = [
        ("dwLength", ctypes.c_uint32),
        ("dwMemoryLoad", ctypes.c_uint32),
        ("ullTotalPhys", ctypes.c_uint64),
        ("ullAvailPhys", ctypes.c_uint64),
        ("ullTotalPageFile", ctypes.c_uint64),
        ("ullAvailPageFile", ctypes.c_uint64),
        ("ullTotalVirtual", ctypes.c_uint64),
        ("ullAvailVirtual", ctypes.c_uint64),
        ("ullAvailExtendedVirtual", ctypes.c_uint64),
    ]


class HostTelemetrySampler:
    """Amostragem stdlib de carga CPU/RAM do host (sem psutil)."""

    @staticmethod
    def _ft_int(ft: _FILETIME) -> int:
        return (int(ft.dwHighDateTime) << 32) | int(ft.dwLowDateTime)

    @classmethod
    def _read_win32_cpu_times(cls) -> Optional[Tuple[int, int, int]]:
        if os.name != "nt":
            return None
        try:
            idle, kernel, user = _FILETIME(), _FILETIME(), _FILETIME()
            ok = ctypes.windll.kernel32.GetSystemTimes(
                ctypes.byref(idle), ctypes.byref(kernel), ctypes.byref(user)
            )
            if ok:
                return cls._ft_int(idle), cls._ft_int(kernel), cls._ft_int(user)
        except Exception:
            pass
        return None

    @staticmethod
    def _read_memory_info() -> Tuple[Optional[float], Optional[float]]:
        if os.name == "nt":
            try:
                st = _MEMORYSTATUSEX()
                st.dwLength = ctypes.sizeof(_MEMORYSTATUSEX)
                if ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(st)):
                    ram_pct = float(st.dwMemoryLoad)
                    avail_mb = round(float(st.ullAvailPhys) / 1048576.0, 2)
                    return ram_pct, avail_mb
            except Exception:
                return None, None
        try:
            with open("/proc/meminfo", "r", encoding="utf-8") as f:
                kv = {}
                for line in f:
                    parts = line.split(":")
                    if len(parts) == 2:
                        num = parts[1].strip().split()[0]
                        kv[parts[0]] = float(num)
                tot = kv.get("MemTotal")
                avail = kv.get("MemAvailable", kv.get("MemFree"))
                if tot and avail is not None:
                    return round((1.0 - avail / tot) * 100.0, 2), round(avail / 1024.0, 2)
        except Exception:
            pass
        return None, None

    @classmethod
    def sample(cls, interval_s: float = 0.05) -> Dict[str, Any]:
        cpu_pct: Optional[float] = None
        if os.name == "nt":
            t0 = cls._read_win32_cpu_times()
            if t0 is not None:
                time.sleep(max(0.01, float(interval_s)))
                t1 = cls._read_win32_cpu_times()
                if t1 is not None:
                    d_idle = max(0, t1[0] - t0[0])
                    d_kernel = max(0, t1[1] - t0[1])
                    d_user = max(0, t1[2] - t0[2])
                    d_total = d_kernel + d_user
                    if d_total > 0:
                        busy = max(0, d_total - d_idle)
                        cpu_pct = round(min(100.0, (busy / d_total) * 100.0), 2)
        elif hasattr(os, "getloadavg"):
            try:
                cpus = max(1, os.cpu_count() or 1)
                cpu_pct = round(min(100.0, (os.getloadavg()[0] / cpus) * 100.0), 2)
            except Exception:
                pass

        ram_pct, avail_mb = cls._read_memory_info()
        return {
            "ts": time.time(),
            "cpu_percent": cpu_pct,
            "ram_percent": ram_pct,
            "mem_avail_mb": avail_mb,
        }


def _clip(x: float, lo: float = 0.0, hi: float = 1.0) -> float:
    return max(lo, min(hi, x))


def _ramp(value: float, on: float, full: float) -> float:
    if full <= on:
        return 1.0 if value >= full else 0.0
    return _clip((value - on) / (full - on))


class NonCircularRegimeDetector:
    """
    Detector F0.5-detector-v1 não-circular:
    Classifica uma janela de medição em `NORMAL` | `TRANSIENT` | `UNKNOWN`
    olhando EXCLUSIVAMENTE telemetria independente de host, proibido por
    construção de inspecionar `speedup` ou veredito do candidato.
    """

    FROZEN_SPEC = {
        "spec_id": "F0.5-detector-v1",
        "outcome_independent": True,
        "inputs": ("dur_ns", "cpu_pct_start", "cpu_pct_end", "mem_avail_mb_end"),
        "signals": {
            "s_dur": {"on": 1.25, "full": 1.50},
            "s_cpu": {"on": 55.0, "full": 80.0},
            "s_mem": {"on": 1.0, "full": 2.5},
        },
        "hard_guard_cpu_peak": 85.0,
    }

    @classmethod
    def classify(cls, telemetry: Dict[str, Any], baseline: Dict[str, Any]) -> Dict[str, Any]:
        # Rejeita explicitamente tentativa de vazar resultado na entrada de telemetria
        if "speedup" in telemetry or "cand_score" in telemetry:
            raise ValueError("NonCircularRegimeDetector proíbe campos de outcome (speedup/cand_score)")

        dur_ns = telemetry.get("dur_ns")
        cpu_start = telemetry.get("cpu_pct_start")
        cpu_end = telemetry.get("cpu_pct_end")
        mem_mb = telemetry.get("mem_avail_mb_end")
        base_dur = baseline.get("dur_ns_med")
        base_mem = baseline.get("mem_avail_mb_med")

        if dur_ns is None or base_dur in (None, 0):
            return {
                "verdict": "UNKNOWN",
                "reason": "telemetria_incompleta",
                "scores": {"s_dur": None, "s_cpu": None, "s_mem": None, "total": None},
            }

        dur_ratio = float(dur_ns) / float(base_dur)
        cpu_peak = max(float(cpu_start or 0.0), float(cpu_end or 0.0))
        mem_drop_gb = max(0.0, (float(base_mem if base_mem is not None else (mem_mb or 0.0)) - float(mem_mb or 0.0)) / 1024.0)

        sig = cls.FROZEN_SPEC["signals"]
        s_dur = _ramp(dur_ratio, sig["s_dur"]["on"], sig["s_dur"]["full"])
        s_cpu = _ramp(cpu_peak, sig["s_cpu"]["on"], sig["s_cpu"]["full"])
        s_mem = _ramp(mem_drop_gb, sig["s_mem"]["on"], sig["s_mem"]["full"])
        total = s_dur + s_cpu + s_mem

        if cpu_peak >= cls.FROZEN_SPEC["hard_guard_cpu_peak"]:
            verdict = "TRANSIENT"
            reason = f"guarda_cpu({cpu_peak:.1f}>=85.0)"
        elif total >= 1.0:
            verdict = "TRANSIENT"
            reason = f"somas={total:.2f}(dur_r={dur_ratio:.2f},cpu_p={cpu_peak:.1f},mem_d={mem_drop_gb:.2f}GB)"
        else:
            verdict = "NORMAL"
            reason = f"somas={total:.2f}"

        return {
            "verdict": verdict,
            "reason": reason,
            "outcome_independent": True,
            "scores": {
                "s_dur": round(s_dur, 3),
                "s_cpu": round(s_cpu, 3),
                "s_mem": round(s_mem, 3),
                "total": round(total, 3),
            },
        }

    @classmethod
    def run_guarded(
        cls,
        measure_fn: Callable[[], Any],
        expected_dur_ns: Optional[float] = None,
        max_retries: int = 2,
    ) -> Tuple[Any, Dict[str, Any]]:
        """Executa medição sob guarda de regime; repete se host estava em pico `TRANSIENT`."""
        last_res = None
        last_rep: Dict[str, Any] = {}
        retries = 0
        for attempt in range(max(1, int(max_retries) + 1)):
            s0 = HostTelemetrySampler.sample(interval_s=0.02)
            t0 = time.perf_counter_ns()
            last_res = measure_fn()
            dur_ns = time.perf_counter_ns() - t0
            s1 = HostTelemetrySampler.sample(interval_s=0.02)
            base_dur = float(expected_dur_ns) if expected_dur_ns and expected_dur_ns > 0 else float(max(1, dur_ns))
            base_mem = s0.get("mem_avail_mb")
            tel = {
                "dur_ns": dur_ns,
                "cpu_pct_start": s0.get("cpu_percent") or 0.0,
                "cpu_pct_end": s1.get("cpu_percent") or 0.0,
                "mem_avail_mb_end": s1.get("mem_avail_mb") if s1.get("mem_avail_mb") is not None else (base_mem or 0.0),
            }
            rep = cls.classify(
                tel,
                {"dur_ns_med": base_dur, "mem_avail_mb_med": base_mem},
            )
            rep["attempt"] = attempt + 1
            rep["retries_used"] = retries
            last_rep = rep
            if rep["verdict"] != "TRANSIENT":
                break
            retries += 1
            time.sleep(0.05)
        return last_res, last_rep


class TriStatePolicyResolver:
    """Política tri-estado RB-3 sem default silencioso (`OK` | `ERROR`)."""

    MISSING_REQUIRED_POLICY = "MISSING_REQUIRED_POLICY"
    INVALID_REQUIRED_POLICY = "INVALID_REQUIRED_POLICY"

    @classmethod
    def resolve_ratio_policy(
        cls,
        rules: Any,
        key: str = "min_round_speedup_ratio",
        ceiling_key: str = "min_speedup_ratio",
        default_ceiling: float = 1.05,
    ) -> Dict[str, Any]:
        if not isinstance(rules, dict) or key not in rules:
            return {"status": "ERROR", "code": cls.MISSING_REQUIRED_POLICY, "value": None}

        raw = rules.get(key)
        # bool é subclasse de int em Python: rejeitar explicitamente
        if isinstance(raw, bool) or not isinstance(raw, (int, float)):
            return {"status": "ERROR", "code": cls.INVALID_REQUIRED_POLICY, "value": None}

        val = float(raw)
        if math.isnan(val) or math.isinf(val) or val <= 0.0:
            return {"status": "ERROR", "code": cls.INVALID_REQUIRED_POLICY, "value": None}

        ceil_raw = rules.get(ceiling_key, default_ceiling)
        if isinstance(ceil_raw, bool) or not isinstance(ceil_raw, (int, float)):
            return {"status": "ERROR", "code": cls.INVALID_REQUIRED_POLICY, "value": None}
        ceil_val = float(ceil_raw)
        if math.isnan(ceil_val) or math.isinf(ceil_val) or val > ceil_val:
            return {"status": "ERROR", "code": cls.INVALID_REQUIRED_POLICY, "value": None}

        return {"status": "OK", "code": None, "value": val}


class HysteresisHomeostasisGuard:
    """
    Homeostase determinística com histerese 3/1 e latch irrevogável `STOP_LATCHED`:
      - 3 leituras críticas consecutivas (CPU >= limit ou RAM >= limit) -> latched=True
      - 1 leitura saudável zera streak enquanto ainda NÃO travado; após travado,
        exige reset explícito (anti-oscilação).
    """

    def __init__(
        self,
        cpu_critical: float = 92.0,
        ram_critical: float = 92.0,
        required_bad_streak: int = 3,
    ) -> None:
        self.hard_limits = {
            "cpu_percent": float(cpu_critical),
            "ram_percent": float(ram_critical),
        }
        self.required_bad = max(1, int(required_bad_streak))
        self.bad_streak = 0
        self.latched = False
        self.latch_reason: Optional[str] = None
        self.latch_ts: Optional[float] = None

    def is_healthy(self, state: Dict[str, Any]) -> Tuple[bool, Optional[str]]:
        bad_parts = []
        for k, lim in self.hard_limits.items():
            v = state.get(k)
            if v is not None and float(v) >= lim:
                bad_parts.append(f"{k}={float(v):.1f}%>={lim:.1f}%")
        return len(bad_parts) == 0, "; ".join(bad_parts) or None

    def evaluate_pressure(self, state: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        if self.latched:
            return {
                "latched": True,
                "paused": True,
                "streak": self.bad_streak,
                "reason": self.latch_reason,
                "status": "HOMEOSTASIS_STOP_LATCHED",
            }
        cur = state if state is not None else HostTelemetrySampler.sample(interval_s=0.02)
        ok, bad_reason = self.is_healthy(cur)
        if ok:
            self.bad_streak = 0
            return {
                "latched": False,
                "paused": False,
                "streak": 0,
                "reason": None,
                "status": "HEALTHY",
            }
        self.bad_streak += 1
        if self.bad_streak >= self.required_bad:
            self.latched = True
            self.latch_ts = time.time()
            self.latch_reason = bad_reason or "pressao_critica_persistente"
            return {
                "latched": True,
                "paused": True,
                "streak": self.bad_streak,
                "reason": self.latch_reason,
                "status": "HOMEOSTASIS_STOP_LATCHED",
            }
        return {
            "latched": False,
            "paused": True,
            "streak": self.bad_streak,
            "reason": bad_reason,
            "status": "PRESSURE_WARNING",
        }

    def reset_for_operator(self) -> None:
        self.bad_streak = 0
        self.latched = False
        self.latch_reason = None
        self.latch_ts = None
