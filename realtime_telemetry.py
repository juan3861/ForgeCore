#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Real-Time Hardware Telemetry & Micro-Architectural Bottleneck Engine (`realtime_telemetry.py`).

100% Python stdlib (`ctypes` Win32 `kernel32.dll`/`psapi.dll` + `threading` + `time` + `tracemalloc`),
fully compatible with `F:\\tools\\forge_core\\hw_telemetry.py`.

Components:
  1. `RealtimeTelemetrySample` & `RealtimeTelemetryStream`:
     High-frequency real-time hardware sampling profiler capturing time-series snapshots of:
       - Instantaneous CPU clock cycles per millisecond (`cycles_per_ms`),
       - Memory working-set growth rate (`rss_slope_kb_per_ms`) & page-fault burst rate (`page_faults_per_ms`),
       - User-to-kernel time ratio (`syscall_pressure_ratio`),
       - Cycle-to-allocation density (`cycles_per_alloc_block`).
  2. `HardwareBottleneckClassifier`:
     Classifies single or baseline-vs-candidate `RealtimeTelemetryStream` instances into deterministic
     micro-architectural bottleneck tags:
       - `CPU_ALU_COMPUTE_BOUND`
       - `MEMORY_ALLOCATION_THRASHING`
       - `PAGE_FAULT_BANDWIDTH_BOUND`
       - `SYSCALL_KERNEL_CONTENTION`
       - `THERMAL_OR_SCHEDULER_JITTER`
     and synthesizes an actionable closed-loop `<REALTIME_HW_GRADIENT>` prompt block for `TextGrad`.
  3. `RealtimeHardwareProfiler`:
     Provides `profile_live_python(...)` and `compare_live_python(...)` for isolated subprocess
     high-frequency telemetry capture, bottleneck regime classification, and `TextGrad` gradient generation.
"""

import ctypes
import json
import math
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import tracemalloc
from dataclasses import asdict, dataclass, field
from typing import Any, Callable, Dict, List, Optional, Tuple, Union

try:
    from hw_telemetry import HWTelemetry, ProcessHWMetrics, PyMemoryMetrics, _FILETIME, _PROCESS_MEMORY_COUNTERS
except ImportError:
    from .hw_telemetry import HWTelemetry, ProcessHWMetrics, PyMemoryMetrics, _FILETIME, _PROCESS_MEMORY_COUNTERS


class _Win32LiveCounters:
    """Direct in-process / cross-handle Win32 hardware counters via kernel32.dll & psapi.dll."""

    def __init__(self, process_handle: Optional[int] = None) -> None:
        self.is_nt = os.name == "nt"
        self._k32 = None
        self._psapi = None
        self._handle = None
        if self.is_nt:
            self._k32 = ctypes.windll.kernel32
            self._psapi = ctypes.windll.psapi
            self._k32.GetCurrentProcess.restype = ctypes.c_void_p
            self._k32.QueryProcessCycleTime.argtypes = [
                ctypes.c_void_p,
                ctypes.POINTER(ctypes.c_uint64),
            ]
            self._k32.QueryProcessCycleTime.restype = ctypes.c_int
            if process_handle is None:
                self._handle = ctypes.c_void_p(self._k32.GetCurrentProcess())
            else:
                self._handle = ctypes.c_void_p(int(process_handle))

    @staticmethod
    def _ft_to_ms(ft: _FILETIME) -> float:
        ticks = (int(ft.dwHighDateTime) << 32) | int(ft.dwLowDateTime)
        return ticks / 10_000.0

    def read_snapshot(self) -> Tuple[int, float, float, float, int]:
        """
        Returns (cpu_cycles, user_ms, kernel_ms, working_set_kb, page_faults).
        """
        if not self.is_nt or self._handle is None:
            return (0, 0.0, 0.0, 0.0, 0)

        cycles = ctypes.c_uint64(0)
        self._k32.QueryProcessCycleTime(self._handle, ctypes.byref(cycles))

        ct, et, kt, ut = _FILETIME(), _FILETIME(), _FILETIME(), _FILETIME()
        self._k32.GetProcessTimes(
            self._handle,
            ctypes.byref(ct),
            ctypes.byref(et),
            ctypes.byref(kt),
            ctypes.byref(ut),
        )

        pmc = _PROCESS_MEMORY_COUNTERS()
        pmc.cb = ctypes.sizeof(pmc)
        self._psapi.GetProcessMemoryInfo(self._handle, ctypes.byref(pmc), pmc.cb)

        user_ms = self._ft_to_ms(ut)
        kernel_ms = self._ft_to_ms(kt)
        rss_kb = float(pmc.WorkingSetSize) / 1024.0
        page_faults = int(pmc.PageFaultCount)
        return (int(cycles.value), user_ms, kernel_ms, rss_kb, page_faults)


@dataclass
class RealtimeTelemetrySample:
    """Single high-frequency hardware telemetry time-series sample."""

    sample_index: int
    timestamp_ms: float
    dt_ms: float
    delta_cycles: int
    cumulative_cycles: int
    cycles_per_ms: float
    rss_kb: float
    delta_rss_kb: float
    rss_slope_kb_per_ms: float
    page_faults: int
    delta_page_faults: int
    page_faults_per_ms: float
    user_ms: float
    kernel_ms: float
    syscall_pressure_ratio: float
    alloc_blocks: int = 0
    traced_mem_kb: float = 0.0
    cycles_per_alloc_block: float = 0.0
    phase: str = "sampler"

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, d: Dict[str, Any]) -> "RealtimeTelemetrySample":
        return cls(
            sample_index=int(d.get("sample_index", 0)),
            timestamp_ms=float(d.get("timestamp_ms", 0.0)),
            dt_ms=float(d.get("dt_ms", 0.0)),
            delta_cycles=int(d.get("delta_cycles", 0)),
            cumulative_cycles=int(d.get("cumulative_cycles", 0)),
            cycles_per_ms=float(d.get("cycles_per_ms", 0.0)),
            rss_kb=float(d.get("rss_kb", 0.0)),
            delta_rss_kb=float(d.get("delta_rss_kb", 0.0)),
            rss_slope_kb_per_ms=float(d.get("rss_slope_kb_per_ms", 0.0)),
            page_faults=int(d.get("page_faults", 0)),
            delta_page_faults=int(d.get("delta_page_faults", 0)),
            page_faults_per_ms=float(d.get("page_faults_per_ms", 0.0)),
            user_ms=float(d.get("user_ms", 0.0)),
            kernel_ms=float(d.get("kernel_ms", 0.0)),
            syscall_pressure_ratio=float(d.get("syscall_pressure_ratio", 0.0)),
            alloc_blocks=int(d.get("alloc_blocks", 0)),
            traced_mem_kb=float(d.get("traced_mem_kb", 0.0)),
            cycles_per_alloc_block=float(d.get("cycles_per_alloc_block", 0.0)),
            phase=str(d.get("phase", "sampler")),
        )


class RealtimeTelemetryStream:
    """
    High-frequency real-time hardware sampling stream & active profiler.
    Can be used both as an active sampler (via dedicated background thread + segmented window probes)
    and as a rich time-series container for analysis by `HardwareBottleneckClassifier`.
    """

    def __init__(
        self,
        sample_interval_ms: float = 1.0,
        track_tracemalloc: bool = True,
        samples: Optional[List[RealtimeTelemetrySample]] = None,
        ok: bool = True,
        backend: str = "win32_realtime_sampler",
        error: str = "",
    ) -> None:
        self.sample_interval_ms = max(0.1, float(sample_interval_ms))
        self.track_tracemalloc = bool(track_tracemalloc)
        self.samples: List[RealtimeTelemetrySample] = list(samples) if samples else []
        self.ok: bool = ok
        self.backend: str = backend
        self.error: str = error

        # Aggregate hardware metrics
        self.total_cycles: int = 0
        self.total_wall_ms: float = 0.0
        self.total_user_ms: float = 0.0
        self.total_kernel_ms: float = 0.0
        self.initial_rss_kb: float = 0.0
        self.peak_rss_kb: float = 0.0
        self.rss_delta_kb: float = 0.0
        self.total_page_faults: int = 0
        self.page_fault_delta: int = 0
        self.peak_traced_kb: float = 0.0
        self.current_traced_kb: float = 0.0
        self.total_alloc_blocks: int = 0

        # Derived real-time rates & densities
        self.mean_cycles_per_ms: float = 0.0
        self.peak_cycles_per_ms: float = 0.0
        self.min_cycles_per_ms: float = 0.0
        self.clock_jitter_cv: float = 0.0
        self.max_rss_slope_kb_per_ms: float = 0.0
        self.mean_rss_slope_kb_per_ms: float = 0.0
        self.max_page_faults_per_ms: float = 0.0
        self.mean_page_faults_per_ms: float = 0.0
        self.syscall_pressure_ratio: float = 0.0
        self.cycles_per_alloc_block: float = 0.0

        # Internal live-sampling state
        self._counters: Optional[_Win32LiveCounters] = None
        self._lock = threading.Lock()
        self._stop_evt = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._started_tracemalloc = False
        self._t0_ns: int = 0
        self._c0: int = 0
        self._u0: float = 0.0
        self._k0: float = 0.0
        self._rss0: float = 0.0
        self._pf0: int = 0
        self._prev_t_ms: float = 0.0
        self._prev_c: int = 0
        self._prev_u: float = 0.0
        self._prev_k: float = 0.0
        self._prev_rss: float = 0.0
        self._prev_pf: int = 0
        self._prev_traced_kb: float = 0.0

        if self.samples:
            self.recompute_aggregates()

    def __len__(self) -> int:
        return len(self.samples)

    @property
    def sample_count(self) -> int:
        return len(self.samples)

    def start(self) -> "RealtimeTelemetryStream":
        """Starts in-process real-time hardware sampling on a high-frequency background thread."""
        self._counters = _Win32LiveCounters()
        self.backend = "win32_realtime_sampler" if self._counters.is_nt else "posix_realtime_sampler"

        c0, u0, k0, rss0, pf0 = self._counters.read_snapshot()
        self._t0_ns = time.perf_counter_ns()
        self._c0 = c0
        self._u0 = u0
        self._k0 = k0
        self._rss0 = rss0
        self._pf0 = pf0
        self.initial_rss_kb = rss0
        self.peak_rss_kb = rss0

        self._prev_t_ms = 0.0
        self._prev_c = c0
        self._prev_u = u0
        self._prev_k = k0
        self._prev_rss = rss0
        self._prev_pf = pf0
        self._prev_traced_kb = 0.0

        self._stop_evt.clear()
        self._thread = threading.Thread(target=self._sampler_loop, name="ForgeRealtimeHWSampler", daemon=True)
        self._thread.start()

        if self.track_tracemalloc and not tracemalloc.is_tracing():
            tracemalloc.start()
            self._started_tracemalloc = True
        elif tracemalloc.is_tracing():
            tracemalloc.reset_peak()
        self._traced_base_kb = (tracemalloc.get_traced_memory()[0] / 1024.0) if tracemalloc.is_tracing() else 0.0
        return self

    def _capture_point(self, phase: str = "sampler") -> Optional[RealtimeTelemetrySample]:
        if self._counters is None:
            return None
        with self._lock:
            traced_cur_kb = 0.0
            traced_peak_kb = 0.0
            if tracemalloc.is_tracing():
                cur_b, peak_b = tracemalloc.get_traced_memory()
                sampler_overhead_kb = len(self.samples) * 1.6 + getattr(self, "_traced_base_kb", 0.0)
                traced_cur_kb = max(0.0, (cur_b / 1024.0) - sampler_overhead_kb)
                traced_peak_kb = max(0.0, (peak_b / 1024.0) - sampler_overhead_kb)
                if traced_peak_kb > self.peak_traced_kb:
                    self.peak_traced_kb = traced_peak_kb
                self.current_traced_kb = traced_cur_kb

            now_ms = (time.perf_counter_ns() - self._t0_ns) / 1_000_000.0
            dt_ms = max(now_ms - self._prev_t_ms, 1e-4)
            c, u, k, rss, pf = self._counters.read_snapshot()

            delta_cycles = max(0, c - self._prev_c)
            cum_cycles = max(0, c - self._c0)
            cycles_per_ms = delta_cycles / dt_ms

            delta_rss_kb = rss - self._prev_rss
            if abs(delta_rss_kb) < 1e-6 and traced_cur_kb > self._prev_traced_kb:
                # Sub-page granularity fallback via tracemalloc working heap delta
                delta_rss_kb = traced_cur_kb - self._prev_traced_kb
            rss_slope = delta_rss_kb / dt_ms

            delta_pf = max(0, pf - self._prev_pf)
            pf_per_ms = delta_pf / dt_ms

            du = max(0.0, u - self._prev_u)
            dk = max(0.0, k - self._prev_k)
            tot_u = max(0.0, u - self._u0)
            tot_k = max(0.0, k - self._k0)
            if (du + dk) > 0:
                syscall_ratio = dk / (du + dk)
            elif (tot_u + tot_k) > 0:
                syscall_ratio = tot_k / (tot_u + tot_k)
            else:
                syscall_ratio = 0.0

            eff_traced_kb = max(traced_cur_kb, traced_peak_kb)
            est_blocks = max(1, int(round(eff_traced_kb * 1024.0 / 64.0))) if eff_traced_kb > 0.5 else 0
            cyc_per_block = (cum_cycles / est_blocks) if est_blocks > 0 else float(cum_cycles)

            if rss > self.peak_rss_kb:
                self.peak_rss_kb = rss

            sample = RealtimeTelemetrySample(
                sample_index=len(self.samples),
                timestamp_ms=round(now_ms, 4),
                dt_ms=round(dt_ms, 4),
                delta_cycles=int(delta_cycles),
                cumulative_cycles=int(cum_cycles),
                cycles_per_ms=round(cycles_per_ms, 2),
                rss_kb=round(rss, 2),
                delta_rss_kb=round(delta_rss_kb, 3),
                rss_slope_kb_per_ms=round(rss_slope, 4),
                page_faults=int(pf),
                delta_page_faults=int(delta_pf),
                page_faults_per_ms=round(pf_per_ms, 4),
                user_ms=round(tot_u, 3),
                kernel_ms=round(tot_k, 3),
                syscall_pressure_ratio=round(syscall_ratio, 4),
                alloc_blocks=int(est_blocks),
                traced_mem_kb=round(traced_cur_kb, 3),
                cycles_per_alloc_block=round(cyc_per_block, 2),
                phase=phase,
            )
            self.samples.append(sample)

            self._prev_t_ms = now_ms
            self._prev_c = c
            self._prev_u = u
            self._prev_k = k
            self._prev_rss = rss
            self._prev_pf = pf
            self._prev_traced_kb = traced_cur_kb
            return sample

    def _sampler_loop(self) -> None:
        interval_s = self.sample_interval_ms / 1000.0
        while not self._stop_evt.is_set():
            self._capture_point(phase="sampler_thread")
            self._stop_evt.wait(interval_s)

    def record_checkpoint(self, phase: str = "rep_window") -> Optional[RealtimeTelemetrySample]:
        """Captures an immediate segmented window boundary sample (guarantees sub-ms coverage)."""
        return self._capture_point(phase=phase)

    def stop(self) -> "RealtimeTelemetryStream":
        """Stops background sampling, captures final snapshot, and computes stream statistics."""
        self._stop_evt.set()
        if self._thread is not None and self._thread.is_alive():
            self._thread.join(timeout=1.0)
        self._capture_point(phase="final_boundary")

        alloc_blocks_final = 0
        if tracemalloc.is_tracing():
            cur_b, peak_b = tracemalloc.get_traced_memory()
            sampler_overhead_kb = len(self.samples) * 1.6 + getattr(self, "_traced_base_kb", 0.0)
            self.current_traced_kb = round(max(0.0, (cur_b / 1024.0) - sampler_overhead_kb), 3)
            self.peak_traced_kb = round(
                max(self.peak_traced_kb, max(0.0, (peak_b / 1024.0) - sampler_overhead_kb)), 3
            )
            snap = tracemalloc.take_snapshot()
            user_traces = [
                t
                for t in snap.traces
                if not any(
                    "realtime_telemetry.py" in f.filename or "threading.py" in f.filename
                    for f in t.traceback
                )
            ]
            alloc_blocks_final = len(user_traces)
            if self._started_tracemalloc:
                tracemalloc.stop()
                self._started_tracemalloc = False

        if self._counters is not None:
            c1, u1, k1, rss1, pf1 = self._counters.read_snapshot()
            self.total_wall_ms = round((time.perf_counter_ns() - self._t0_ns) / 1_000_000.0, 4)
            self.total_cycles = max(0, c1 - self._c0)
            self.total_user_ms = round(max(0.0, u1 - self._u0), 3)
            self.total_kernel_ms = round(max(0.0, k1 - self._k0), 3)
            self.peak_rss_kb = round(max(self.peak_rss_kb, rss1), 2)
            self.rss_delta_kb = round(max(0.0, self.peak_rss_kb - self.initial_rss_kb), 2)
            self.total_page_faults = int(pf1)
            self.page_fault_delta = max(0, int(pf1 - self._pf0))

        peak_sample_blocks = max((s.alloc_blocks for s in self.samples), default=0)
        self.total_alloc_blocks = max(alloc_blocks_final, peak_sample_blocks)

        self.recompute_aggregates()
        return self

    def __enter__(self) -> "RealtimeTelemetryStream":
        return self.start()

    def __exit__(self, exc_type: Any, exc_val: Any, exc_tb: Any) -> None:
        self.stop()

    def recompute_aggregates(self) -> None:
        """Computes aggregate rates, slopes, jitter CV, and cycle-to-allocation density from samples."""
        if not self.samples:
            return

        if self.total_cycles <= 0:
            self.total_cycles = max(s.cumulative_cycles for s in self.samples)
        if self.total_wall_ms <= 0.0:
            self.total_wall_ms = max(s.timestamp_ms for s in self.samples)
        if self.peak_rss_kb <= 0.0:
            self.peak_rss_kb = max(s.rss_kb for s in self.samples)
        if self.initial_rss_kb <= 0.0:
            self.initial_rss_kb = self.samples[0].rss_kb
        if self.rss_delta_kb == 0.0:
            self.rss_delta_kb = round(max(0.0, self.peak_rss_kb - self.initial_rss_kb), 2)
        if self.page_fault_delta <= 0:
            self.page_fault_delta = sum(max(0, s.delta_page_faults) for s in self.samples)
        if self.total_page_faults <= 0:
            self.total_page_faults = max(s.page_faults for s in self.samples)
        if self.peak_traced_kb <= 0.0:
            self.peak_traced_kb = max((s.traced_mem_kb for s in self.samples), default=0.0)
        if self.total_alloc_blocks <= 0:
            self.total_alloc_blocks = max((s.alloc_blocks for s in self.samples), default=0)

        active_rates = [s.cycles_per_ms for s in self.samples if s.cycles_per_ms > 0]
        if active_rates:
            mean_rate = sum(active_rates) / len(active_rates)
            self.mean_cycles_per_ms = round(mean_rate, 2)
            self.peak_cycles_per_ms = round(max(active_rates), 2)
            self.min_cycles_per_ms = round(min(active_rates), 2)
            if len(active_rates) >= 2 and mean_rate > 0:
                variance = sum((r - mean_rate) ** 2 for r in active_rates) / len(active_rates)
                self.clock_jitter_cv = round(math.sqrt(variance) / mean_rate, 4)
            else:
                self.clock_jitter_cv = 0.0
        elif self.total_wall_ms > 0:
            rate = self.total_cycles / self.total_wall_ms
            self.mean_cycles_per_ms = round(rate, 2)
            self.peak_cycles_per_ms = round(rate, 2)
            self.min_cycles_per_ms = round(rate, 2)

        slopes = [s.rss_slope_kb_per_ms for s in self.samples]
        pos_slopes = [max(0.0, x) for x in slopes]
        self.max_rss_slope_kb_per_ms = round(max(pos_slopes, default=0.0), 4)
        self.mean_rss_slope_kb_per_ms = round(
            (sum(pos_slopes) / len(pos_slopes)) if pos_slopes else 0.0, 4
        )

        pf_rates = [s.page_faults_per_ms for s in self.samples]
        self.max_page_faults_per_ms = round(max(pf_rates, default=0.0), 4)
        self.mean_page_faults_per_ms = round(
            (sum(pf_rates) / len(pf_rates)) if pf_rates else 0.0, 4
        )

        tot_cpu_ms = self.total_user_ms + self.total_kernel_ms
        if tot_cpu_ms > 0:
            self.syscall_pressure_ratio = round(self.total_kernel_ms / tot_cpu_ms, 4)
        else:
            sample_ratios = [s.syscall_pressure_ratio for s in self.samples if s.syscall_pressure_ratio > 0]
            self.syscall_pressure_ratio = round(
                (sum(sample_ratios) / len(sample_ratios)) if sample_ratios else 0.0, 4
            )

        denom_blocks = max(1, self.total_alloc_blocks)
        self.cycles_per_alloc_block = round(self.total_cycles / denom_blocks, 2)

        for s in self.samples:
            if s.alloc_blocks <= 0 and self.total_alloc_blocks > 0:
                s.alloc_blocks = self.total_alloc_blocks
            if s.cycles_per_alloc_block <= 0 and self.cycles_per_alloc_block > 0:
                s.cycles_per_alloc_block = self.cycles_per_alloc_block

    def to_process_hw_metrics(self) -> ProcessHWMetrics:
        """Converts this stream into a `ProcessHWMetrics` instance compatible with `hw_telemetry.py`."""
        return ProcessHWMetrics(
            ok=self.ok,
            cpu_cycles=self.total_cycles,
            user_ms=self.total_user_ms,
            kernel_ms=self.total_kernel_ms,
            wall_ms=self.total_wall_ms,
            peak_rss_kb=self.peak_rss_kb,
            page_faults=self.total_page_faults,
            backend=self.backend,
            error=self.error,
        )

    def to_dict(self) -> Dict[str, Any]:
        return {
            "ok": self.ok,
            "backend": self.backend,
            "sample_count": len(self.samples),
            "sample_interval_ms": self.sample_interval_ms,
            "total_cycles": self.total_cycles,
            "total_wall_ms": self.total_wall_ms,
            "total_user_ms": self.total_user_ms,
            "total_kernel_ms": self.total_kernel_ms,
            "initial_rss_kb": self.initial_rss_kb,
            "peak_rss_kb": self.peak_rss_kb,
            "rss_delta_kb": self.rss_delta_kb,
            "total_page_faults": self.total_page_faults,
            "page_fault_delta": self.page_fault_delta,
            "peak_traced_kb": self.peak_traced_kb,
            "current_traced_kb": self.current_traced_kb,
            "total_alloc_blocks": self.total_alloc_blocks,
            "mean_cycles_per_ms": self.mean_cycles_per_ms,
            "peak_cycles_per_ms": self.peak_cycles_per_ms,
            "min_cycles_per_ms": self.min_cycles_per_ms,
            "clock_jitter_cv": self.clock_jitter_cv,
            "max_rss_slope_kb_per_ms": self.max_rss_slope_kb_per_ms,
            "mean_rss_slope_kb_per_ms": self.mean_rss_slope_kb_per_ms,
            "max_page_faults_per_ms": self.max_page_faults_per_ms,
            "mean_page_faults_per_ms": self.mean_page_faults_per_ms,
            "syscall_pressure_ratio": self.syscall_pressure_ratio,
            "cycles_per_alloc_block": self.cycles_per_alloc_block,
            "samples": [s.to_dict() for s in self.samples],
            "error": self.error,
        }

    @classmethod
    def from_dict(cls, d: Dict[str, Any]) -> "RealtimeTelemetryStream":
        samples = [RealtimeTelemetrySample.from_dict(s) for s in d.get("samples", [])]
        stream = cls(
            sample_interval_ms=float(d.get("sample_interval_ms", 1.0)),
            samples=samples,
            ok=bool(d.get("ok", True)),
            backend=str(d.get("backend", "win32_realtime_sampler")),
            error=str(d.get("error", "")),
        )
        stream.total_cycles = int(d.get("total_cycles", stream.total_cycles))
        stream.total_wall_ms = float(d.get("total_wall_ms", stream.total_wall_ms))
        stream.total_user_ms = float(d.get("total_user_ms", stream.total_user_ms))
        stream.total_kernel_ms = float(d.get("total_kernel_ms", stream.total_kernel_ms))
        stream.initial_rss_kb = float(d.get("initial_rss_kb", stream.initial_rss_kb))
        stream.peak_rss_kb = float(d.get("peak_rss_kb", stream.peak_rss_kb))
        stream.rss_delta_kb = float(d.get("rss_delta_kb", stream.rss_delta_kb))
        stream.total_page_faults = int(d.get("total_page_faults", stream.total_page_faults))
        stream.page_fault_delta = int(d.get("page_fault_delta", stream.page_fault_delta))
        stream.peak_traced_kb = float(d.get("peak_traced_kb", stream.peak_traced_kb))
        stream.current_traced_kb = float(d.get("current_traced_kb", stream.current_traced_kb))
        stream.total_alloc_blocks = int(d.get("total_alloc_blocks", stream.total_alloc_blocks))
        stream.recompute_aggregates()
        return stream

    def summary(self) -> str:
        return (
            f"samples={len(self.samples)} total_cycles={self.total_cycles:,} "
            f"wall_ms={self.total_wall_ms:.3f} cycles_per_ms={self.mean_cycles_per_ms:,.1f} "
            f"peak_rss_kb={self.peak_rss_kb:.1f} peak_traced_kb={self.peak_traced_kb:.2f} "
            f"page_fault_delta={self.page_fault_delta} alloc_blocks={self.total_alloc_blocks} "
            f"syscall_ratio={self.syscall_pressure_ratio:.3f} jitter_cv={self.clock_jitter_cv:.3f}"
        )


class BottleneckClassification(dict):
    """
    Hybrid dict + attribute object representing a micro-architectural bottleneck diagnosis
    and closed-loop `<REALTIME_HW_GRADIENT>` feedback block.
    """

    def __init__(
        self,
        primary_regime: str,
        active_regimes: List[str],
        regime_scores: Dict[str, float],
        metrics_summary: Dict[str, Any],
        textgrad_prompt: str,
        rationale: str = "",
    ) -> None:
        super().__init__(
            primary_regime=primary_regime,
            regime=primary_regime,
            active_regimes=active_regimes,
            regime_scores=regime_scores,
            metrics_summary=metrics_summary,
            textgrad_prompt=textgrad_prompt,
            textgrad_feedback=textgrad_prompt,
            rationale=rationale,
        )
        self.primary_regime = primary_regime
        self.regime = primary_regime
        self.active_regimes = active_regimes
        self.regime_scores = regime_scores
        self.metrics_summary = metrics_summary
        self.textgrad_prompt = textgrad_prompt
        self.textgrad_feedback = textgrad_prompt
        self.rationale = rationale

    def to_dict(self) -> Dict[str, Any]:
        return dict(self)


class HardwareBottleneckClassifier:
    """
    Analyzes a `RealtimeTelemetryStream` (or pair of baseline vs candidate streams)
    and classifies the physical bottleneck regime into deterministic tags:
      - `CPU_ALU_COMPUTE_BOUND`
      - `MEMORY_ALLOCATION_THRASHING`
      - `PAGE_FAULT_BANDWIDTH_BOUND`
      - `SYSCALL_KERNEL_CONTENTION`
      - `THERMAL_OR_SCHEDULER_JITTER`
    and generates an actionable closed-loop `<REALTIME_HW_GRADIENT>` prompt block for `TextGrad`.
    """

    CPU_ALU_COMPUTE_BOUND = "CPU_ALU_COMPUTE_BOUND"
    MEMORY_ALLOCATION_THRASHING = "MEMORY_ALLOCATION_THRASHING"
    PAGE_FAULT_BANDWIDTH_BOUND = "PAGE_FAULT_BANDWIDTH_BOUND"
    SYSCALL_KERNEL_CONTENTION = "SYSCALL_KERNEL_CONTENTION"
    THERMAL_OR_SCHEDULER_JITTER = "THERMAL_OR_SCHEDULER_JITTER"

    ALL_REGIMES = (
        CPU_ALU_COMPUTE_BOUND,
        MEMORY_ALLOCATION_THRASHING,
        PAGE_FAULT_BANDWIDTH_BOUND,
        SYSCALL_KERNEL_CONTENTION,
        THERMAL_OR_SCHEDULER_JITTER,
    )

    _REGIME_DIRECTIVES: Dict[str, str] = {
        CPU_ALU_COMPUTE_BOUND: (
            "Execution is dominated by user-space ALU/execution-port cycles with minimal heap churn. "
            "Reduce algorithmic time complexity (e.g., closed-form algebraic identity, strength reduction, "
            "loop-invariant hoisting, or SIMD/vectorized register accumulation)."
        ),
        MEMORY_ALLOCATION_THRASHING: (
            "High heap allocation density and working-set expansion detected in hot path. "
            "Eliminate transient list/object comprehensions, replace materialized containers with "
            "O(1) scalar accumulators, generators, or pre-allocated buffers."
        ),
        PAGE_FAULT_BANDWIDTH_BOUND: (
            "Sustained virtual-memory page-fault bursts and DRAM bandwidth saturation detected. "
            "Avoid large contiguous allocation spikes, stream data in cache-resident tiles, "
            "or collapse O(N) memory passes into register-resident formulas."
        ),
        SYSCALL_KERNEL_CONTENTION: (
            "Elevated kernel-mode CPU time ratio (syscall / OS handle / I/O contention). "
            "Batch or eliminate syscalls, locks, and OS transitions inside the inner loop."
        ),
        THERMAL_OR_SCHEDULER_JITTER: (
            "High clock-frequency variance (cycles/ms jitter across sampling windows) indicating OS scheduler "
            "preemption or DVFS thermal throttling. Shorten critical section duration and avoid blocking calls."
        ),
    }

    @classmethod
    def classify_stream(cls, stream: RealtimeTelemetryStream) -> BottleneckClassification:
        """Deterministically classifies a single `RealtimeTelemetryStream` into physical bottleneck regimes."""
        stream.recompute_aggregates()

        scores: Dict[str, float] = {r: 0.0 for r in cls.ALL_REGIMES}

        # 1. MEMORY_ALLOCATION_THRASHING score
        traced_kb = stream.peak_traced_kb
        rss_slope = stream.max_rss_slope_kb_per_ms
        alloc_blocks = stream.total_alloc_blocks
        cyc_per_blk = stream.cycles_per_alloc_block

        mem_score = 0.0
        if traced_kb >= 64.0:
            mem_score += min(3.5, math.log2(traced_kb / 16.0))
        elif traced_kb >= 16.0:
            mem_score += 0.8
        if rss_slope >= 25.0 and traced_kb >= 16.0:
            mem_score += min(2.5, rss_slope / 40.0)
        if alloc_blocks >= 25 and traced_kb >= 16.0:
            mem_score += min(2.0, alloc_blocks / 50.0)
        if 0 < cyc_per_blk < 250_000 and traced_kb >= 16.0:
            mem_score += 1.2
        scores[cls.MEMORY_ALLOCATION_THRASHING] = round(mem_score, 4)

        # 2. PAGE_FAULT_BANDWIDTH_BOUND score
        pf_delta = stream.page_fault_delta
        pf_rate = stream.max_page_faults_per_ms
        rss_delta = stream.rss_delta_kb
        pf_score = 0.0
        if pf_delta >= 150:
            pf_score += min(3.0, pf_delta / 250.0)
        elif pf_delta >= 25:
            pf_score += 0.9
        if pf_rate >= 8.0:
            pf_score += min(2.5, pf_rate / 15.0)
        if rss_delta >= 1024.0:
            pf_score += min(2.0, rss_delta / 2048.0)
        scores[cls.PAGE_FAULT_BANDWIDTH_BOUND] = round(pf_score, 4)

        # 3. SYSCALL_KERNEL_CONTENTION score
        # Guard against Windows GetProcessTimes 15.625ms timer-quantum straddling on sub-20ms runs
        sys_ratio = stream.syscall_pressure_ratio
        valid_kernel_window = (
            stream.total_wall_ms >= 20.0
            or (stream.total_kernel_ms > 16.0 and stream.total_kernel_ms <= stream.total_wall_ms * 1.1)
        )
        sys_score = 0.0
        if valid_kernel_window:
            if sys_ratio >= 0.35 and stream.total_kernel_ms >= 5.0:
                sys_score += 2.5 + (sys_ratio - 0.35) * 5.0
            elif sys_ratio >= 0.25 and stream.total_kernel_ms >= 2.0:
                sys_score += 1.2
        scores[cls.SYSCALL_KERNEL_CONTENTION] = round(sys_score, 4)

        # 4. THERMAL_OR_SCHEDULER_JITTER score
        jitter_cv = stream.clock_jitter_cv
        jitter_score = 0.0
        if len(stream.samples) >= 4 and jitter_cv >= 0.65:
            jitter_score += 1.8 + (jitter_cv - 0.65) * 2.0
        elif len(stream.samples) >= 4 and jitter_cv >= 0.45:
            jitter_score += 0.75
        scores[cls.THERMAL_OR_SCHEDULER_JITTER] = round(jitter_score, 4)

        # 5. CPU_ALU_COMPUTE_BOUND score
        alu_score = 1.25
        if traced_kb < 16.0 and rss_delta < 256.0:
            alu_score += 1.75
        if sys_ratio < 0.25 or not valid_kernel_window:
            alu_score += 0.5
        if stream.mean_cycles_per_ms >= 500_000:
            alu_score += 0.6
        scores[cls.CPU_ALU_COMPUTE_BOUND] = round(alu_score, 4)

        ranked = sorted(scores.items(), key=lambda kv: (-kv[1], cls.ALL_REGIMES.index(kv[0])))
        primary_regime = ranked[0][0]
        active_regimes = [r for r, sc in ranked if sc >= 1.25] or [primary_regime]

        metrics_summary = {
            "sample_count": len(stream.samples),
            "total_cycles": stream.total_cycles,
            "total_wall_ms": stream.total_wall_ms,
            "mean_cycles_per_ms": stream.mean_cycles_per_ms,
            "peak_rss_kb": stream.peak_rss_kb,
            "rss_delta_kb": stream.rss_delta_kb,
            "max_rss_slope_kb_per_ms": stream.max_rss_slope_kb_per_ms,
            "page_fault_delta": stream.page_fault_delta,
            "max_page_faults_per_ms": stream.max_page_faults_per_ms,
            "peak_traced_kb": stream.peak_traced_kb,
            "total_alloc_blocks": stream.total_alloc_blocks,
            "cycles_per_alloc_block": stream.cycles_per_alloc_block,
            "syscall_pressure_ratio": stream.syscall_pressure_ratio,
            "clock_jitter_cv": stream.clock_jitter_cv,
        }

        rationale = (
            f"Primary regime={primary_regime} (score={scores[primary_regime]:.2f}); "
            f"cycles={stream.total_cycles:,}, traced_heap={stream.peak_traced_kb:.2f}KB, "
            f"rss_slope={stream.max_rss_slope_kb_per_ms:.2f}KB/ms, "
            f"pf_rate={stream.max_page_faults_per_ms:.2f}/ms, "
            f"syscall_ratio={stream.syscall_pressure_ratio:.3f}, "
            f"jitter_cv={stream.clock_jitter_cv:.3f}."
        )

        textgrad_prompt = cls.format_realtime_hw_gradient(
            primary_regime=primary_regime,
            active_regimes=active_regimes,
            regime_scores=scores,
            base_stream=stream,
            cand_stream=None,
        )

        return BottleneckClassification(
            primary_regime=primary_regime,
            active_regimes=active_regimes,
            regime_scores=scores,
            metrics_summary=metrics_summary,
            textgrad_prompt=textgrad_prompt,
            rationale=rationale,
        )

    @classmethod
    def classify_comparison(
        cls,
        base_stream: RealtimeTelemetryStream,
        cand_stream: RealtimeTelemetryStream,
    ) -> BottleneckClassification:
        """
        Analyzes a baseline vs candidate `RealtimeTelemetryStream` pair, classifies both regimes,
        evaluates hardware transition improvement, and generates a closed-loop `<REALTIME_HW_GRADIENT>`.
        """
        base_cls = cls.classify_stream(base_stream)
        cand_cls = cls.classify_stream(cand_stream)

        cyc_speedup = (
            (base_stream.total_cycles / cand_stream.total_cycles)
            if (base_stream.total_cycles > 0 and cand_stream.total_cycles > 0)
            else 1.0
        )
        traced_drop_kb = base_stream.peak_traced_kb - cand_stream.peak_traced_kb
        pf_drop = base_stream.page_fault_delta - cand_stream.page_fault_delta

        metrics_summary = {
            "base_regime": base_cls.primary_regime,
            "cand_regime": cand_cls.primary_regime,
            "cycle_speedup": round(cyc_speedup, 4),
            "base_cycles": base_stream.total_cycles,
            "cand_cycles": cand_stream.total_cycles,
            "base_peak_traced_kb": base_stream.peak_traced_kb,
            "cand_peak_traced_kb": cand_stream.peak_traced_kb,
            "traced_kb_reduction": round(traced_drop_kb, 3),
            "base_page_fault_delta": base_stream.page_fault_delta,
            "cand_page_fault_delta": cand_stream.page_fault_delta,
            "page_fault_reduction": int(pf_drop),
            "base_samples": len(base_stream.samples),
            "cand_samples": len(cand_stream.samples),
        }

        rationale = (
            f"Transition {base_cls.primary_regime} -> {cand_cls.primary_regime} | "
            f"cycle_speedup={cyc_speedup:.2f}x ({base_stream.total_cycles:,} -> {cand_stream.total_cycles:,} cycles), "
            f"traced_heap_delta={-traced_drop_kb:+.2f}KB, page_fault_delta={-pf_drop:+d}."
        )

        textgrad_prompt = cls.format_realtime_hw_gradient(
            primary_regime=base_cls.primary_regime,
            active_regimes=base_cls.active_regimes,
            regime_scores=base_cls.regime_scores,
            base_stream=base_stream,
            cand_stream=cand_stream,
            cand_regime=cand_cls.primary_regime,
        )

        result = BottleneckClassification(
            primary_regime=base_cls.primary_regime,
            active_regimes=base_cls.active_regimes,
            regime_scores=base_cls.regime_scores,
            metrics_summary=metrics_summary,
            textgrad_prompt=textgrad_prompt,
            rationale=rationale,
        )
        result["base_regime"] = base_cls.primary_regime
        result["cand_regime"] = cand_cls.primary_regime
        result.base_regime = base_cls.primary_regime
        result.cand_regime = cand_cls.primary_regime
        return result

    @classmethod
    def classify(
        cls,
        stream_or_base: RealtimeTelemetryStream,
        cand_stream: Optional[RealtimeTelemetryStream] = None,
    ) -> BottleneckClassification:
        """Unified classifier entry point for single stream or (baseline, candidate) pair."""
        if cand_stream is not None:
            return cls.classify_comparison(stream_or_base, cand_stream)
        return cls.classify_stream(stream_or_base)

    @classmethod
    def format_realtime_hw_gradient(
        cls,
        primary_regime: str,
        active_regimes: List[str],
        regime_scores: Dict[str, float],
        base_stream: RealtimeTelemetryStream,
        cand_stream: Optional[RealtimeTelemetryStream] = None,
        cand_regime: Optional[str] = None,
    ) -> str:
        """Generates the closed-loop `<REALTIME_HW_GRADIENT>` block for TextGrad."""
        directive = cls._REGIME_DIRECTIVES.get(
            primary_regime,
            cls._REGIME_DIRECTIVES[cls.CPU_ALU_COMPUTE_BOUND],
        )
        lines = [
            "<REALTIME_HW_GRADIENT>",
            f"  primary_bottleneck_regime: {primary_regime}",
            f"  active_regimes: {', '.join(active_regimes)}",
            (
                f"  telemetry_timeseries: samples={len(base_stream.samples)} "
                f"total_cycles={base_stream.total_cycles:,} "
                f"cycles_per_ms={base_stream.mean_cycles_per_ms:,.1f} "
                f"rss_slope_kb_per_ms={base_stream.max_rss_slope_kb_per_ms:.3f} "
                f"page_faults_per_ms={base_stream.max_page_faults_per_ms:.3f} "
                f"syscall_pressure_ratio={base_stream.syscall_pressure_ratio:.4f} "
                f"cycles_per_alloc_block={base_stream.cycles_per_alloc_block:,.1f} "
                f"peak_traced_kb={base_stream.peak_traced_kb:.2f}"
            ),
        ]
        if cand_stream is not None:
            cyc_sp = (
                (base_stream.total_cycles / cand_stream.total_cycles)
                if (base_stream.total_cycles > 0 and cand_stream.total_cycles > 0)
                else 1.0
            )
            lines.append(
                f"  candidate_transition: {primary_regime} -> {cand_regime or primary_regime} "
                f"(cycle_speedup={cyc_sp:.2f}x, "
                f"cycles={base_stream.total_cycles:,}->{cand_stream.total_cycles:,}, "
                f"traced_kb={base_stream.peak_traced_kb:.2f}->{cand_stream.peak_traced_kb:.2f}, "
                f"page_fault_delta={cand_stream.page_fault_delta - base_stream.page_fault_delta:+d})"
            )
        lines.append(f"  prescription: {directive}")
        lines.append("</REALTIME_HW_GRADIENT>")
        return "\n".join(lines)


class LiveProfileResult(dict):
    """Hybrid dict + attribute container returned by `RealtimeHardwareProfiler`."""

    def __getattr__(self, name: str) -> Any:
        try:
            return self[name]
        except KeyError as exc:
            raise AttributeError(name) from exc


class RealtimeHardwareProfiler:
    """
    Executes live Python workloads in an isolated subprocess with an active in-process
    Win32 high-frequency sampling thread + segmented repetition window probes,
    returning full time-series telemetry, deterministic bottleneck regime classification,
    and actionable `<REALTIME_HW_GRADIENT>` feedback for `TextGrad`.
    """

    @classmethod
    def profile_live_python(
        cls,
        code: str,
        func_name: str = "run_benchmark",
        sample_interval_ms: float = 2.0,
        reps: int = 3,
        timeout_s: float = 10.0,
    ) -> LiveProfileResult:
        """
        Profiles `func_name` defined in `code` using both a high-frequency background sampler thread
        (`sample_interval_ms`) and per-repetition hardware counter checkpoints (`reps`),
        returning a `LiveProfileResult` dict/object containing `stream`, `samples`, `regime`,
        `classification`, and `textgrad_feedback`.
        """
        scratch_dir = os.path.join(os.path.dirname(os.path.abspath(__file__)), ".scratch")
        os.makedirs(scratch_dir, exist_ok=True)
        this_dir = os.path.dirname(os.path.abspath(__file__))

        driver = (
            "import json, sys\n"
            f"sys.path.insert(0, {this_dir!r})\n"
            "from realtime_telemetry import RealtimeTelemetryStream\n"
            f"SRC = {code!r}\n"
            f"FN = {func_name!r}\n"
            f"INTERVAL_MS = {max(0.2, float(sample_interval_ms))}\n"
            f"REPS = {max(1, int(reps))}\n"
            "ns = {}\n"
            "exec(SRC, ns)\n"
            "fn = ns.get(FN)\n"
            "if not callable(fn):\n"
            "    print('__RT_TELEMETRY_JSON__:' + json.dumps({'ok': False, 'error': f'Function {FN} not callable'}))\n"
            "    raise SystemExit(0)\n"
            "stream = RealtimeTelemetryStream(sample_interval_ms=INTERVAL_MS, track_tracemalloc=True)\n"
            "stream.start()\n"
            "try:\n"
            "    for r in range(REPS):\n"
            "        fn()\n"
            "        stream.record_checkpoint(phase=f'rep_{r}')\n"
            "finally:\n"
            "    stream.stop()\n"
            "print('__RT_TELEMETRY_JSON__:' + json.dumps(stream.to_dict()))\n"
        )

        path = None
        try:
            with tempfile.NamedTemporaryFile(
                "w", suffix=".py", dir=scratch_dir, delete=False, encoding="utf-8"
            ) as tmp:
                tmp.write(driver)
                path = tmp.name

            proc = subprocess.Popen(
                [sys.executable, path],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )
            try:
                stdout, stderr = proc.communicate(timeout=timeout_s)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.communicate()
                empty_stream = RealtimeTelemetryStream(ok=False, error=f"timeout ({timeout_s}s)")
                return LiveProfileResult(
                    ok=False,
                    error=f"timeout ({timeout_s}s)",
                    stream=empty_stream,
                    samples=[],
                    sample_count=0,
                    regime="UNKNOWN",
                    classification={},
                    textgrad_feedback="",
                )

            if proc.returncode != 0:
                err_msg = (stderr or f"exit={proc.returncode}")[:240]
                empty_stream = RealtimeTelemetryStream(ok=False, error=err_msg)
                return LiveProfileResult(
                    ok=False,
                    error=err_msg,
                    stream=empty_stream,
                    samples=[],
                    sample_count=0,
                    regime="UNKNOWN",
                    classification={},
                    textgrad_feedback="",
                )

            payload: Optional[Dict[str, Any]] = None
            for ln in reversed(stdout.splitlines()):
                if ln.startswith("__RT_TELEMETRY_JSON__:"):
                    payload = json.loads(ln.split("__RT_TELEMETRY_JSON__:", 1)[1])
                    break

            if not payload or not payload.get("ok", False):
                err_msg = (payload.get("error") if payload else "missing telemetry output") or "unknown error"
                empty_stream = RealtimeTelemetryStream(ok=False, error=str(err_msg))
                return LiveProfileResult(
                    ok=False,
                    error=str(err_msg),
                    stream=empty_stream,
                    samples=[],
                    sample_count=0,
                    regime="UNKNOWN",
                    classification={},
                    textgrad_feedback="",
                )

            stream = RealtimeTelemetryStream.from_dict(payload)
            classification = HardwareBottleneckClassifier.classify_stream(stream)

            return LiveProfileResult(
                ok=True,
                backend=stream.backend,
                stream=stream,
                samples=stream.samples,
                sample_count=len(stream.samples),
                total_cycles=stream.total_cycles,
                total_wall_ms=stream.total_wall_ms,
                total_user_ms=stream.total_user_ms,
                total_kernel_ms=stream.total_kernel_ms,
                peak_rss_kb=stream.peak_rss_kb,
                rss_delta_kb=stream.rss_delta_kb,
                peak_traced_kb=stream.peak_traced_kb,
                total_alloc_blocks=stream.total_alloc_blocks,
                page_fault_delta=stream.page_fault_delta,
                mean_cycles_per_ms=stream.mean_cycles_per_ms,
                max_rss_slope_kb_per_ms=stream.max_rss_slope_kb_per_ms,
                max_page_faults_per_ms=stream.max_page_faults_per_ms,
                syscall_pressure_ratio=stream.syscall_pressure_ratio,
                cycles_per_alloc_block=stream.cycles_per_alloc_block,
                regime=classification.primary_regime,
                primary_regime=classification.primary_regime,
                active_regimes=classification.active_regimes,
                classification=classification,
                textgrad_feedback=classification.textgrad_prompt,
                error="",
            )
        except Exception as e:
            err_msg = str(e)[:240]
            empty_stream = RealtimeTelemetryStream(ok=False, error=err_msg)
            return LiveProfileResult(
                ok=False,
                error=err_msg,
                stream=empty_stream,
                samples=[],
                sample_count=0,
                regime="UNKNOWN",
                classification={},
                textgrad_feedback="",
            )
        finally:
            if path and os.path.exists(path):
                try:
                    os.remove(path)
                except OSError:
                    pass

    @classmethod
    def compare_live_python(
        cls,
        base_code: str,
        cand_code: str,
        func_name: str = "run_benchmark",
        sample_interval_ms: float = 2.0,
        reps: int = 3,
        timeout_s: float = 10.0,
    ) -> LiveProfileResult:
        """
        Profiles both `base_code` and `cand_code` with real-time hardware sampling,
        computes cycle speedup, allocation/page-fault reductions, regime transition,
        and returns a unified report with `textgrad_feedback`.
        """
        host_s0 = None
        host_regime: Dict[str, Any] = {"verdict": "NORMAL", "outcome_independent": True}
        try:
            from host_regime_guard import HostTelemetrySampler, NonCircularRegimeDetector
            host_s0 = HostTelemetrySampler.sample(interval_s=0.01)
            t_host_0 = time.perf_counter_ns()
        except Exception:
            t_host_0 = 0

        base_prof = cls.profile_live_python(
            base_code,
            func_name=func_name,
            sample_interval_ms=sample_interval_ms,
            reps=reps,
            timeout_s=timeout_s,
        )
        cand_prof = cls.profile_live_python(
            cand_code,
            func_name=func_name,
            sample_interval_ms=sample_interval_ms,
            reps=reps,
            timeout_s=timeout_s,
        )

        if host_s0 is not None and t_host_0:
            try:
                dur_host_ns = max(1, time.perf_counter_ns() - t_host_0)
                host_s1 = HostTelemetrySampler.sample(interval_s=0.01)
                host_regime = NonCircularRegimeDetector.classify(
                    {
                        "dur_ns": dur_host_ns,
                        "cpu_pct_start": host_s0.get("cpu_percent") or 0.0,
                        "cpu_pct_end": host_s1.get("cpu_percent") or 0.0,
                        "mem_avail_mb_end": host_s1.get("mem_avail_mb") if host_s1.get("mem_avail_mb") is not None else (host_s0.get("mem_avail_mb") or 0.0),
                    },
                    {"dur_ns_med": dur_host_ns, "mem_avail_mb_med": host_s0.get("mem_avail_mb")},
                )
            except Exception:
                pass

        if not base_prof.get("ok") or not cand_prof.get("ok"):
            return LiveProfileResult(
                ok=False,
                error=base_prof.get("error") or cand_prof.get("error") or "profile failed",
                base_profile=base_prof,
                cand_profile=cand_prof,
                cycle_speedup=1.0,
                textgrad_feedback="",
            )

        b_stream: RealtimeTelemetryStream = base_prof["stream"]
        c_stream: RealtimeTelemetryStream = cand_prof["stream"]

        cycle_speedup = (
            (b_stream.total_cycles / c_stream.total_cycles)
            if (b_stream.total_cycles > 0 and c_stream.total_cycles > 0)
            else (
                (b_stream.total_wall_ms / c_stream.total_wall_ms)
                if (b_stream.total_wall_ms > 0 and c_stream.total_wall_ms > 0)
                else 1.0
            )
        )
        wall_speedup = (
            (b_stream.total_wall_ms / c_stream.total_wall_ms)
            if (b_stream.total_wall_ms > 0 and c_stream.total_wall_ms > 0)
            else 1.0
        )
        traced_red_pct = (
            ((b_stream.peak_traced_kb - c_stream.peak_traced_kb) / b_stream.peak_traced_kb * 100.0)
            if b_stream.peak_traced_kb > 0
            else 0.0
        )
        rss_red_pct = (
            ((b_stream.peak_rss_kb - c_stream.peak_rss_kb) / b_stream.peak_rss_kb * 100.0)
            if b_stream.peak_rss_kb > 0
            else 0.0
        )
        alloc_block_drop = b_stream.total_alloc_blocks - c_stream.total_alloc_blocks
        pf_drop = b_stream.page_fault_delta - c_stream.page_fault_delta

        comp_classification = HardwareBottleneckClassifier.classify_comparison(b_stream, c_stream)

        return LiveProfileResult(
            ok=True,
            backend=b_stream.backend,
            base_profile=base_prof,
            cand_profile=cand_prof,
            base_stream=b_stream,
            cand_stream=c_stream,
            base_samples=b_stream.samples,
            cand_samples=c_stream.samples,
            base_sample_count=len(b_stream.samples),
            cand_sample_count=len(c_stream.samples),
            base_cpu_cycles=b_stream.total_cycles,
            cand_cpu_cycles=c_stream.total_cycles,
            cycle_speedup=round(cycle_speedup, 4),
            wall_speedup=round(wall_speedup, 4),
            base_peak_traced_kb=b_stream.peak_traced_kb,
            cand_peak_traced_kb=c_stream.peak_traced_kb,
            traced_ram_reduction_pct=round(traced_red_pct, 2),
            base_peak_rss_kb=b_stream.peak_rss_kb,
            cand_peak_rss_kb=c_stream.peak_rss_kb,
            rss_reduction_pct=round(rss_red_pct, 2),
            base_alloc_blocks=b_stream.total_alloc_blocks,
            cand_alloc_blocks=c_stream.total_alloc_blocks,
            alloc_block_drop=int(alloc_block_drop),
            base_page_fault_delta=b_stream.page_fault_delta,
            cand_page_fault_delta=c_stream.page_fault_delta,
            page_fault_drop=int(pf_drop),
            base_regime=base_prof["regime"],
            cand_regime=cand_prof["regime"],
            host_regime=host_regime,
            regime_classification=comp_classification,
            classification=comp_classification,
            textgrad_feedback=comp_classification.textgrad_prompt,
            error="",
        )

    _NATIVE_WIN32_INSTRUMENT = r"""
/* --- ForgeCore Realtime Native Win32 Telemetry Window --- */
#ifdef __cplusplus
extern "C" {
#endif
__declspec(dllimport) void* __stdcall GetCurrentProcess(void);
__declspec(dllimport) int __stdcall QueryProcessCycleTime(void*, unsigned long long*);
__declspec(dllimport) int __stdcall GetProcessTimes(void*, void*, void*, void*, void*);
__declspec(dllimport) int __stdcall K32GetProcessMemoryInfo(void*, void*, unsigned int);
__declspec(dllimport) int __stdcall QueryPerformanceFrequency(long long*);
__declspec(dllimport) int __stdcall QueryPerformanceCounter(long long*);
#ifdef __cplusplus
}
#endif
#include <stdio.h>
struct __fc_rt_pmc {
    unsigned int cb;
    unsigned int PageFaultCount;
    unsigned long long PeakWorkingSetSize;
    unsigned long long WorkingSetSize;
    unsigned long long QuotaPeakPagedPoolUsage;
    unsigned long long QuotaPagedPoolUsage;
    unsigned long long QuotaPeakNonPagedPoolUsage;
    unsigned long long QuotaNonPagedPoolUsage;
    unsigned long long PagefileUsage;
    unsigned long long PeakPagefileUsage;
};
static unsigned long long __fc_rt_c0 = 0, __fc_rt_c1 = 0;
static long long __fc_rt_t0 = 0, __fc_rt_t1 = 0, __fc_rt_tf = 1;
static unsigned long long __fc_rt_u0 = 0, __fc_rt_k0 = 0;
static struct __fc_rt_pmc __fc_rt_m0, __fc_rt_m1;
__attribute__((constructor(101))) static void __fc_rt_win_start(void) {
    void* h = GetCurrentProcess();
    QueryPerformanceFrequency(&__fc_rt_tf);
    QueryPerformanceCounter(&__fc_rt_t0);
    QueryProcessCycleTime(h, &__fc_rt_c0);
    unsigned long long ct = 0, et = 0;
    GetProcessTimes(h, &ct, &et, &__fc_rt_k0, &__fc_rt_u0);
    __fc_rt_m0.cb = sizeof(__fc_rt_m0);
    K32GetProcessMemoryInfo(h, &__fc_rt_m0, __fc_rt_m0.cb);
}
__attribute__((destructor(101))) static void __fc_rt_win_end(void) {
    void* h = GetCurrentProcess();
    QueryPerformanceCounter(&__fc_rt_t1);
    QueryProcessCycleTime(h, &__fc_rt_c1);
    unsigned long long ct = 0, et = 0, k1 = 0, u1 = 0;
    GetProcessTimes(h, &ct, &et, &k1, &u1);
    __fc_rt_m1.cb = sizeof(__fc_rt_m1);
    K32GetProcessMemoryInfo(h, &__fc_rt_m1, __fc_rt_m1.cb);
    double wall_ms = (double)(__fc_rt_t1 - __fc_rt_t0) * 1000.0 / (double)(__fc_rt_tf > 0 ? __fc_rt_tf : 1);
    double u_ms = (double)(u1 > __fc_rt_u0 ? u1 - __fc_rt_u0 : 0) / 10000.0;
    double k_ms = (double)(k1 > __fc_rt_k0 ? k1 - __fc_rt_k0 : 0) / 10000.0;
    unsigned long long cyc = (__fc_rt_c1 > __fc_rt_c0) ? (__fc_rt_c1 - __fc_rt_c0) : 0;
    unsigned int pf0 = __fc_rt_m0.PageFaultCount;
    unsigned int pf1 = __fc_rt_m1.PageFaultCount;
    unsigned int pfd = (pf1 > pf0) ? (pf1 - pf0) : 0;
    double rss0_kb = (double)__fc_rt_m0.WorkingSetSize / 1024.0;
    double peak_kb = (double)__fc_rt_m1.PeakWorkingSetSize / 1024.0;
    fprintf(stderr, "__RT_NATIVE_MAIN__:{\"c0\":%llu,\"c1\":%llu,\"cycles\":%llu,\"wall_ms\":%.4f,\"user_ms\":%.3f,\"kernel_ms\":%.3f,\"pf0\":%u,\"pf1\":%u,\"pf_delta\":%u,\"rss0_kb\":%.2f,\"peak_rss_kb\":%.2f}\n",
            __fc_rt_c0, __fc_rt_c1, cyc, wall_ms, u_ms, k_ms, pf0, pf1, pfd, rss0_kb, peak_kb);
}
"""

    @staticmethod
    def _resolve_native_compiler(lang: str = "cpp", cc: Optional[str] = None) -> Optional[str]:
        if cc and os.path.exists(cc):
            return cc
        l = (lang or "cpp").lower()
        if l in ("c", "gcc"):
            cands = [
                os.environ.get("FORGECORE_CC"),
                r"F:\tools\gcc-16.2.0\mingw64\bin\gcc.exe",
                shutil.which("gcc"),
                r"F:\tools\llvm-mingw-20260922-ucrt-x86_64\bin\clang.exe",
                shutil.which("clang"),
            ]
        else:
            cands = [
                os.environ.get("FORGECORE_CXX"),
                r"F:\tools\gcc-16.2.0\mingw64\bin\g++.exe",
                shutil.which("g++"),
                r"F:\tools\llvm-mingw-20260922-ucrt-x86_64\bin\clang++.exe",
                shutil.which("clang++"),
            ]
        for c in cands:
            if c and os.path.exists(c):
                return c
        return None

    @staticmethod
    def _read_handle_peak_rss_kb(process_handle: Any) -> float:
        if os.name != "nt" or process_handle is None:
            return 0.0
        try:
            pmc = _PROCESS_MEMORY_COUNTERS()
            pmc.cb = ctypes.sizeof(pmc)
            ctypes.windll.psapi.GetProcessMemoryInfo(
                ctypes.c_void_p(int(process_handle)), ctypes.byref(pmc), pmc.cb
            )
            return float(pmc.PeakWorkingSetSize) / 1024.0
        except Exception:
            return 0.0

    @classmethod
    def profile_live_native(
        cls,
        code: str,
        lang: str = "cpp",
        sample_interval_ms: float = 2.0,
        timeout_s: float = 15.0,
        cc: Optional[str] = None,
        extra_flags: Optional[List[str]] = None,
    ) -> LiveProfileResult:
        """
        Compiles native C/C++ `code` with `-O3` (plus `-S` assembly analysis via `HWTelemetry`),
        executes the compiled binary while sampling live Win32 handle counters
        (`QueryProcessCycleTime`, `GetProcessTimes`, `GetProcessMemoryInfo`),
        classifies the physical bottleneck regime, and generates `<REALTIME_HW_GRADIENT>`.
        """
        l = (lang or "cpp").lower()
        compiler = cls._resolve_native_compiler(lang=l, cc=cc)
        if not compiler:
            empty_stream = RealtimeTelemetryStream(ok=False, backend="native_compiler_missing", error="No C/C++ compiler found")
            return LiveProfileResult(
                ok=False,
                error="No C/C++ compiler found (g++/gcc/clang++)",
                stream=empty_stream,
                samples=[],
                sample_count=0,
                regime="UNKNOWN",
                classification={},
                textgrad_feedback="",
            )

        base_dir = os.path.dirname(os.path.abspath(__file__))
        scratch_root_dir = os.environ.get("FORGECORE_SCRATCH") or os.path.join(base_dir, ".scratch")
        tid = threading.get_ident() % 97
        slot_dir = os.path.join(scratch_root_dir, "slots", f"rt_native_{tid}")
        os.makedirs(slot_dir, exist_ok=True)

        ext = ".c" if l in ("c", "gcc") else ".cpp"
        raw_src_path = os.path.join(slot_dir, f"target_raw{ext}")
        inst_src_path = os.path.join(slot_dir, f"target_inst{ext}")
        asm_path = os.path.join(slot_dir, "target.s")
        exe_path = os.path.join(slot_dir, "target_bin.exe" if os.name == "nt" else "target_bin")
        out_path = os.path.join(slot_dir, "stdout.txt")
        err_path = os.path.join(slot_dir, "stderr.txt")

        with open(raw_src_path, "w", encoding="utf-8") as f:
            f.write(code)

        flags = list(extra_flags) if extra_flags else []
        vec_remarks: List[str] = []
        rpass_flags = ["-Rpass=loop-vectorize", "-Rpass-missed=loop-vectorize"] if "clang" in os.path.basename(compiler).lower() else []
        asm_metrics = HWTelemetry.analyze_assembly("")
        try:
            asm_proc = subprocess.run(
                [compiler, "-O3", *flags, *rpass_flags, "-S", raw_src_path, "-o", asm_path],
                capture_output=True,
                text=True,
                timeout=max(10.0, timeout_s),
            )
            if asm_proc.stderr:
                vec_remarks = [
                    ln.strip()
                    for ln in asm_proc.stderr.splitlines()
                    if ("loop-vectorize" in ln.lower() or "vectorized loop" in ln.lower() or "remark:" in ln.lower())
                ][:8]
            if asm_proc.returncode == 0 and os.path.exists(asm_path):
                with open(asm_path, "r", encoding="utf-8", errors="ignore") as af:
                    asm_metrics = HWTelemetry.analyze_assembly(af.read())
        except Exception:
            pass
        asm_dict = asdict(asm_metrics)
        asm_dict["vectorize_remarks"] = vec_remarks
        asm_dict["wpr_etw_present"] = os.path.exists(r"C:\Windows\System32\wpr.exe")

        has_main = bool(re.search(r"\bmain\s*\(", code))
        compiled_ok = False
        compile_err = ""
        if os.name == "nt" and has_main:
            with open(inst_src_path, "w", encoding="utf-8") as f:
                f.write(code + "\n" + cls._NATIVE_WIN32_INSTRUMENT)
            try:
                c_proc = subprocess.run(
                    [compiler, "-O3", *flags, inst_src_path, "-o", exe_path, "-lkernel32"],
                    capture_output=True,
                    text=True,
                    timeout=max(15.0, timeout_s),
                )
                if c_proc.returncode == 0:
                    compiled_ok = True
                else:
                    compile_err = (c_proc.stderr or c_proc.stdout or "")[:400]
            except Exception as exc:
                compile_err = str(exc)[:400]

        if not compiled_ok:
            try:
                c_proc = subprocess.run(
                    [compiler, "-O3", *flags, raw_src_path, "-o", exe_path],
                    capture_output=True,
                    text=True,
                    timeout=max(15.0, timeout_s),
                )
                if c_proc.returncode != 0:
                    err_msg = (c_proc.stderr or c_proc.stdout or compile_err or f"compile failed ({c_proc.returncode})")[:400]
                    empty_stream = RealtimeTelemetryStream(ok=False, backend="win32_native_live_sampler", error=err_msg)
                    return LiveProfileResult(
                        ok=False,
                        error=err_msg,
                        compiler=compiler,
                        asm_metrics=asdict(asm_metrics),
                        stream=empty_stream,
                        samples=[],
                        sample_count=0,
                        regime="UNKNOWN",
                        classification={},
                        textgrad_feedback="",
                    )
            except Exception as exc:
                err_msg = str(exc)[:400]
                empty_stream = RealtimeTelemetryStream(ok=False, backend="win32_native_live_sampler", error=err_msg)
                return LiveProfileResult(
                    ok=False,
                    error=err_msg,
                    compiler=compiler,
                    asm_metrics=asdict(asm_metrics),
                    stream=empty_stream,
                    samples=[],
                    sample_count=0,
                    regime="UNKNOWN",
                    classification={},
                    textgrad_feedback="",
                )

        raw_snaps: List[Tuple[float, int, float, float, float, int, float]] = []
        t0_ns = time.perf_counter_ns()
        interval_s = min(max(0.0005, float(sample_interval_ms) / 1000.0), 0.005)
        returncode = -1
        stdout_text = ""
        stderr_text = ""
        peak_rss_seen = 0.0

        try:
            with open(out_path, "w", encoding="utf-8") as f_out, open(err_path, "w", encoding="utf-8") as f_err:
                proc = subprocess.Popen(
                    [exe_path],
                    stdout=f_out,
                    stderr=f_err,
                    cwd=slot_dir,
                )
                proc_handle = getattr(proc, "_handle", None)
                counters = _Win32LiveCounters(process_handle=proc_handle)

                while True:
                    now_ms = (time.perf_counter_ns() - t0_ns) / 1_000_000.0
                    c, u, k, rss, pf = counters.read_snapshot()
                    pk = cls._read_handle_peak_rss_kb(proc_handle)
                    if pk > peak_rss_seen:
                        peak_rss_seen = pk
                    raw_snaps.append((now_ms, c, u, k, rss, pf, pk))

                    rc = proc.poll()
                    if rc is not None:
                        returncode = rc
                        break
                    if (now_ms / 1000.0) > timeout_s:
                        proc.kill()
                        proc.wait()
                        empty_stream = RealtimeTelemetryStream(ok=False, backend="win32_native_live_sampler", error=f"timeout ({timeout_s}s)")
                        return LiveProfileResult(
                            ok=False,
                            error=f"timeout ({timeout_s}s)",
                            compiler=compiler,
                            asm_metrics=asdict(asm_metrics),
                            stream=empty_stream,
                            samples=[],
                            sample_count=0,
                            regime="UNKNOWN",
                            classification={},
                            textgrad_feedback="",
                        )
                    time.sleep(interval_s)

                # Capture final post-exit handle counters before releasing process object
                now_ms = (time.perf_counter_ns() - t0_ns) / 1_000_000.0
                c, u, k, rss, pf = counters.read_snapshot()
                pk = cls._read_handle_peak_rss_kb(proc_handle)
                if pk > peak_rss_seen:
                    peak_rss_seen = pk
                raw_snaps.append((now_ms, c, u, k, rss, pf, pk))

            with open(out_path, "r", encoding="utf-8", errors="replace") as f_out:
                stdout_text = f_out.read()
            with open(err_path, "r", encoding="utf-8", errors="replace") as f_err:
                stderr_raw = f_err.read()
        except Exception as exc:
            err_msg = str(exc)[:300]
            empty_stream = RealtimeTelemetryStream(ok=False, backend="win32_native_live_sampler", error=err_msg)
            return LiveProfileResult(
                ok=False,
                error=err_msg,
                compiler=compiler,
                asm_metrics=asdict(asm_metrics),
                stream=empty_stream,
                samples=[],
                sample_count=0,
                regime="UNKNOWN",
                classification={},
                textgrad_feedback="",
            )

        main_tel: Optional[Dict[str, Any]] = None
        clean_err_lines: List[str] = []
        for ln in stderr_raw.splitlines():
            if ln.startswith("__RT_NATIVE_MAIN__:"):
                try:
                    main_tel = json.loads(ln.split("__RT_NATIVE_MAIN__:", 1)[1])
                except Exception:
                    pass
            else:
                clean_err_lines.append(ln)
        stderr_text = "\n".join(clean_err_lines)

        if returncode != 0:
            err_msg = (stderr_text or f"exit={returncode}")[:300]
            empty_stream = RealtimeTelemetryStream(ok=False, backend="win32_native_live_sampler", error=err_msg)
            return LiveProfileResult(
                ok=False,
                error=err_msg,
                compiler=compiler,
                asm_metrics=asdict(asm_metrics),
                stdout=stdout_text,
                stream=empty_stream,
                samples=[],
                sample_count=0,
                regime="UNKNOWN",
                classification={},
                textgrad_feedback="",
            )

        backend = "win32_native_live_sampler" if os.name == "nt" else "posix_native_sampler"
        samples: List[RealtimeTelemetrySample] = []
        stream = RealtimeTelemetryStream(
            sample_interval_ms=sample_interval_ms,
            track_tracemalloc=False,
            ok=True,
            backend=backend,
        )

        if main_tel is not None:
            c0 = int(main_tel.get("c0", 0))
            c1 = int(main_tel.get("c1", c0))
            tot_cycles = max(0, int(main_tel.get("cycles", max(0, c1 - c0))))
            tot_wall_ms = max(0.001, float(main_tel.get("wall_ms", 0.001)))
            tot_user_ms = max(0.0, float(main_tel.get("user_ms", 0.0)))
            tot_kernel_ms = max(0.0, float(main_tel.get("kernel_ms", 0.0)))
            pf0 = int(main_tel.get("pf0", 0))
            pf1 = int(main_tel.get("pf1", pf0))
            pf_delta = max(0, int(main_tel.get("pf_delta", max(0, pf1 - pf0))))
            rss0_kb = float(main_tel.get("rss0_kb", 0.0))
            peak_kb = max(rss0_kb, float(main_tel.get("peak_rss_kb", rss0_kb)))

            in_window = [s for s in raw_snaps if c0 <= s[1] <= c1]
            prev_t_ms = 0.0
            prev_cum_c = 0
            prev_cum_pf = 0
            prev_rss = rss0_kb
            win_t0_ms = in_window[0][0] if in_window else 0.0

            for idx, (snap_ms, sc, su, sk, srss, spf, _spk) in enumerate(in_window):
                rel_t = max(0.001, (snap_ms - win_t0_ms) + 0.5)
                if rel_t <= prev_t_ms:
                    rel_t = prev_t_ms + 0.5
                dt_ms = max(rel_t - prev_t_ms, 1e-4)
                cum_c = max(prev_cum_c, sc - c0)
                delta_c = max(0, cum_c - prev_cum_c)
                cum_pf = max(prev_cum_pf, spf - pf0)
                delta_pf = max(0, cum_pf - prev_cum_pf)
                cur_rss = srss if srss > 64.0 else prev_rss
                delta_rss = cur_rss - prev_rss
                tot_cpu = tot_user_ms + tot_kernel_ms
                sys_ratio = (tot_kernel_ms / tot_cpu) if tot_cpu > 0 else 0.0

                samples.append(
                    RealtimeTelemetrySample(
                        sample_index=len(samples),
                        timestamp_ms=round(rel_t, 4),
                        dt_ms=round(dt_ms, 4),
                        delta_cycles=int(delta_c),
                        cumulative_cycles=int(cum_c),
                        cycles_per_ms=round(delta_c / dt_ms, 2),
                        rss_kb=round(cur_rss, 2),
                        delta_rss_kb=round(delta_rss, 3),
                        rss_slope_kb_per_ms=round(delta_rss / dt_ms, 4),
                        page_faults=int(spf),
                        delta_page_faults=int(delta_pf),
                        page_faults_per_ms=round(delta_pf / dt_ms, 4),
                        user_ms=round(tot_user_ms, 3),
                        kernel_ms=round(tot_kernel_ms, 3),
                        syscall_pressure_ratio=round(sys_ratio, 4),
                        alloc_blocks=0,
                        traced_mem_kb=0.0,
                        cycles_per_alloc_block=float(cum_c),
                        phase="live_handle_poll",
                    )
                )
                prev_t_ms = rel_t
                prev_cum_c = cum_c
                prev_cum_pf = cum_pf
                prev_rss = cur_rss

            end_t = max(tot_wall_ms, prev_t_ms + (0.001 if in_window else 0.0))
            dt_end = max(end_t - prev_t_ms, 1e-4)
            rem_c = max(0, tot_cycles - prev_cum_c)
            rem_pf = max(0, pf_delta - prev_cum_pf)
            rem_rss = max(0.0, peak_kb - prev_rss)
            tot_cpu = tot_user_ms + tot_kernel_ms
            sys_ratio = (tot_kernel_ms / tot_cpu) if tot_cpu > 0 else 0.0

            samples.append(
                RealtimeTelemetrySample(
                    sample_index=len(samples),
                    timestamp_ms=round(end_t, 4),
                    dt_ms=round(dt_end, 4),
                    delta_cycles=int(rem_c),
                    cumulative_cycles=int(tot_cycles),
                    cycles_per_ms=round(rem_c / dt_end, 2),
                    rss_kb=round(peak_kb, 2),
                    delta_rss_kb=round(rem_rss, 3),
                    rss_slope_kb_per_ms=round(rem_rss / dt_end, 4),
                    page_faults=int(pf1),
                    delta_page_faults=int(rem_pf),
                    page_faults_per_ms=round(rem_pf / dt_end, 4),
                    user_ms=round(tot_user_ms, 3),
                    kernel_ms=round(tot_kernel_ms, 3),
                    syscall_pressure_ratio=round(sys_ratio, 4),
                    alloc_blocks=0,
                    traced_mem_kb=0.0,
                    cycles_per_alloc_block=float(tot_cycles),
                    phase="main_exit_boundary",
                )
            )
            stream.samples = samples
            stream.total_cycles = tot_cycles
            stream.total_wall_ms = round(tot_wall_ms, 4)
            stream.total_user_ms = round(tot_user_ms, 3)
            stream.total_kernel_ms = round(tot_kernel_ms, 3)
            stream.initial_rss_kb = round(rss0_kb, 2)
            stream.peak_rss_kb = round(peak_kb, 2)
            stream.rss_delta_kb = round(max(0.0, peak_kb - rss0_kb), 2)
            stream.total_page_faults = pf1
            stream.page_fault_delta = pf_delta
            stream.recompute_aggregates()
        else:
            # Uninstrumented fallback directly from raw Win32 handle snapshots
            s0 = raw_snaps[0]
            c0, u0, k0, rss0, pf0 = s0[1], s0[2], s0[3], s0[4], s0[5]
            prev_t, prev_c, prev_u, prev_k, prev_rss, prev_pf = 0.0, c0, u0, k0, rss0, pf0
            for snap_ms, sc, su, sk, srss, spf, spk in raw_snaps[1:]:
                dt_ms = max(snap_ms - prev_t, 1e-4)
                eff_rss = srss if srss > 64.0 else spk
                dc = max(0, sc - prev_c)
                cum_c = max(0, sc - c0)
                drss = eff_rss - prev_rss
                dpf = max(0, spf - prev_pf)
                du = max(0.0, su - prev_u)
                dk = max(0.0, sk - prev_k)
                sys_ratio = (dk / (du + dk)) if (du + dk) > 0 else 0.0
                samples.append(
                    RealtimeTelemetrySample(
                        sample_index=len(samples),
                        timestamp_ms=round(snap_ms, 4),
                        dt_ms=round(dt_ms, 4),
                        delta_cycles=int(dc),
                        cumulative_cycles=int(cum_c),
                        cycles_per_ms=round(dc / dt_ms, 2),
                        rss_kb=round(eff_rss, 2),
                        delta_rss_kb=round(drss, 3),
                        rss_slope_kb_per_ms=round(drss / dt_ms, 4),
                        page_faults=int(spf),
                        delta_page_faults=int(dpf),
                        page_faults_per_ms=round(dpf / dt_ms, 4),
                        user_ms=round(max(0.0, su - u0), 3),
                        kernel_ms=round(max(0.0, sk - k0), 3),
                        syscall_pressure_ratio=round(sys_ratio, 4),
                        phase="live_handle_poll",
                    )
                )
                prev_t, prev_c, prev_u, prev_k, prev_rss, prev_pf = snap_ms, sc, su, sk, eff_rss, spf
            last = raw_snaps[-1]
            stream.samples = samples
            stream.total_cycles = max(0, last[1] - c0)
            stream.total_wall_ms = round(last[0], 4)
            stream.total_user_ms = round(max(0.0, last[2] - u0), 3)
            stream.total_kernel_ms = round(max(0.0, last[3] - k0), 3)
            stream.initial_rss_kb = round(rss0, 2)
            stream.peak_rss_kb = round(max(rss0, peak_rss_seen), 2)
            stream.rss_delta_kb = round(max(0.0, stream.peak_rss_kb - rss0), 2)
            stream.total_page_faults = int(last[5])
            stream.page_fault_delta = max(0, int(last[5]) - pf0)
            stream.recompute_aggregates()

        classification = HardwareBottleneckClassifier.classify_stream(stream)
        vec_line = (f"  vectorize: {'; '.join(vec_remarks[:3])}\n") if vec_remarks else ""
        asm_note = (
            f"\n<NATIVE_ASM_TELEMETRY>\n"
            f"  compiler: {os.path.basename(compiler)} -O3\n"
            f"  {asm_metrics.summary()}\n"
            f"{vec_line}"
            f"</NATIVE_ASM_TELEMETRY>"
        )
        feedback = classification.textgrad_prompt + asm_note

        return LiveProfileResult(
            ok=True,
            backend=stream.backend,
            lang=l,
            compiler=compiler,
            asm_metrics=asm_dict,
            stdout=stdout_text,
            stderr=stderr_text,
            live_handle_polls=len(raw_snaps),
            stream=stream,
            samples=stream.samples,
            sample_count=len(stream.samples),
            total_cycles=stream.total_cycles,
            total_wall_ms=stream.total_wall_ms,
            total_user_ms=stream.total_user_ms,
            total_kernel_ms=stream.total_kernel_ms,
            peak_rss_kb=stream.peak_rss_kb,
            rss_delta_kb=stream.rss_delta_kb,
            peak_traced_kb=stream.peak_traced_kb,
            total_alloc_blocks=stream.total_alloc_blocks,
            page_fault_delta=stream.page_fault_delta,
            mean_cycles_per_ms=stream.mean_cycles_per_ms,
            max_rss_slope_kb_per_ms=stream.max_rss_slope_kb_per_ms,
            max_page_faults_per_ms=stream.max_page_faults_per_ms,
            syscall_pressure_ratio=stream.syscall_pressure_ratio,
            cycles_per_alloc_block=stream.cycles_per_alloc_block,
            regime=classification.primary_regime,
            primary_regime=classification.primary_regime,
            active_regimes=classification.active_regimes,
            classification=classification,
            textgrad_feedback=feedback,
            error="",
        )

    @classmethod
    def compare_live_native(
        cls,
        base_code: str,
        cand_code: str,
        lang: str = "cpp",
        sample_interval_ms: float = 2.0,
        timeout_s: float = 15.0,
        cc: Optional[str] = None,
        extra_flags: Optional[List[str]] = None,
    ) -> LiveProfileResult:
        """
        Profiles both `base_code` and `cand_code` natively (g++/gcc/clang++ -O3 + -S assembly +
        live Win32 handle sampling), computes cycle speedup, RSS/page-fault reductions,
        assembly instruction deltas, regime transition, and `<REALTIME_HW_GRADIENT>`.
        """
        base_prof = cls.profile_live_native(
            base_code,
            lang=lang,
            sample_interval_ms=sample_interval_ms,
            timeout_s=timeout_s,
            cc=cc,
            extra_flags=extra_flags,
        )
        cand_prof = cls.profile_live_native(
            cand_code,
            lang=lang,
            sample_interval_ms=sample_interval_ms,
            timeout_s=timeout_s,
            cc=cc,
            extra_flags=extra_flags,
        )

        if not base_prof.get("ok") or not cand_prof.get("ok"):
            return LiveProfileResult(
                ok=False,
                lang=(lang or "cpp").lower(),
                error=base_prof.get("error") or cand_prof.get("error") or "native profile failed",
                base_profile=base_prof,
                cand_profile=cand_prof,
                cycle_speedup=1.0,
                textgrad_feedback="",
            )

        b_stream: RealtimeTelemetryStream = base_prof["stream"]
        c_stream: RealtimeTelemetryStream = cand_prof["stream"]

        cycle_speedup = (
            (b_stream.total_cycles / c_stream.total_cycles)
            if (b_stream.total_cycles > 0 and c_stream.total_cycles > 0)
            else (
                (b_stream.total_wall_ms / c_stream.total_wall_ms)
                if (b_stream.total_wall_ms > 0 and c_stream.total_wall_ms > 0)
                else 1.0
            )
        )
        wall_speedup = (
            (b_stream.total_wall_ms / c_stream.total_wall_ms)
            if (b_stream.total_wall_ms > 0 and c_stream.total_wall_ms > 0)
            else 1.0
        )
        rss_red_pct = (
            ((b_stream.peak_rss_kb - c_stream.peak_rss_kb) / b_stream.peak_rss_kb * 100.0)
            if b_stream.peak_rss_kb > 0
            else 0.0
        )
        pf_drop = b_stream.page_fault_delta - c_stream.page_fault_delta
        parity_ok = base_prof.get("stdout", "").strip() == cand_prof.get("stdout", "").strip()

        comp_classification = HardwareBottleneckClassifier.classify_comparison(b_stream, c_stream)
        b_asm = base_prof.get("asm_metrics", {})
        c_asm = cand_prof.get("asm_metrics", {})
        asm_note = (
            f"\n<NATIVE_ASM_TELEMETRY>\n"
            f"  compiler: {os.path.basename(base_prof.get('compiler', 'g++'))} -O3\n"
            f"  base_asm: insns={b_asm.get('total_insns', 0)} simd={b_asm.get('simd_insns', 0)} "
            f"branches={b_asm.get('branch_insns', 0)} spills={b_asm.get('stack_spills', 0)}\n"
            f"  cand_asm: insns={c_asm.get('total_insns', 0)} simd={c_asm.get('simd_insns', 0)} "
            f"branches={c_asm.get('branch_insns', 0)} spills={c_asm.get('stack_spills', 0)}\n"
            f"</NATIVE_ASM_TELEMETRY>"
        )

        return LiveProfileResult(
            ok=True,
            backend=b_stream.backend,
            lang=(lang or "cpp").lower(),
            compiler=base_prof.get("compiler", ""),
            parity_ok=parity_ok,
            base_profile=base_prof,
            cand_profile=cand_prof,
            base_asm_metrics=b_asm,
            cand_asm_metrics=c_asm,
            base_stream=b_stream,
            cand_stream=c_stream,
            base_samples=b_stream.samples,
            cand_samples=c_stream.samples,
            base_sample_count=len(b_stream.samples),
            cand_sample_count=len(c_stream.samples),
            base_cpu_cycles=b_stream.total_cycles,
            cand_cpu_cycles=c_stream.total_cycles,
            cycle_speedup=round(cycle_speedup, 4),
            wall_speedup=round(wall_speedup, 4),
            base_peak_rss_kb=b_stream.peak_rss_kb,
            cand_peak_rss_kb=c_stream.peak_rss_kb,
            rss_reduction_pct=round(rss_red_pct, 2),
            base_page_fault_delta=b_stream.page_fault_delta,
            cand_page_fault_delta=c_stream.page_fault_delta,
            page_fault_drop=int(pf_drop),
            base_regime=base_prof["regime"],
            cand_regime=cand_prof["regime"],
            regime_classification=comp_classification,
            classification=comp_classification,
            textgrad_feedback=comp_classification.textgrad_prompt + asm_note,
            error="",
        )


if __name__ == "__main__":
    print("=" * 78)
    print("REAL-TIME HARDWARE TELEMETRY & MICRO-ARCHITECTURAL BOTTLENECK ENGINE TEST")
    print("=" * 78)

    BASE_WORKLOAD = (
        "def run_benchmark():\n"
        "    return sum([i * i for i in range(1, 150000)])\n"
    )
    CAND_WORKLOAD = (
        "def run_benchmark():\n"
        "    n = 149999\n"
        "    return n * (n + 1) * (2 * n + 1) // 6\n"
    )

    # Verify functional equivalence first
    ns_b: Dict[str, Any] = {}
    ns_c: Dict[str, Any] = {}
    exec(BASE_WORKLOAD, ns_b)
    exec(CAND_WORKLOAD, ns_c)
    val_b = ns_b["run_benchmark"]()
    val_c = ns_c["run_benchmark"]()
    assert val_b == val_c, f"Semantic mismatch: {val_b} != {val_c}"

    comparison = RealtimeHardwareProfiler.compare_live_python(
        BASE_WORKLOAD,
        CAND_WORKLOAD,
        func_name="run_benchmark",
        sample_interval_ms=1.5,
        reps=3,
        timeout_s=15.0,
    )

    assert comparison["ok"], f"Profiler failed: {comparison.get('error')}"
    base_stream: RealtimeTelemetryStream = comparison["base_stream"]
    cand_stream: RealtimeTelemetryStream = comparison["cand_stream"]

    print(f"[Baseline Stream]  {base_stream.summary()}")
    print(f"[Candidate Stream] {cand_stream.summary()}")
    print(f"[Regime Diagnosis] Baseline={comparison['base_regime']} -> Candidate={comparison['cand_regime']}")
    print(
        f"[Hardware Deltas]  cycle_speedup={comparison['cycle_speedup']:.2f}x | "
        f"traced_ram_reduction={comparison['traced_ram_reduction_pct']:.2f}% | "
        f"page_fault_drop={comparison['page_fault_drop']} | "
        f"alloc_block_drop={comparison['alloc_block_drop']}"
    )
    print("\n[Closed-Loop TextGrad Feedback]")
    print(comparison["textgrad_feedback"])

    # Empirical assertions required by specification:
    assert len(base_stream.samples) > 0, "Expected >0 real-time telemetry samples for baseline"
    assert len(cand_stream.samples) > 0, "Expected >0 real-time telemetry samples for candidate"
    assert comparison["cycle_speedup"] > 10.0, f"Expected significant CPU cycle speedup, got {comparison['cycle_speedup']}"
    assert (
        comparison["traced_ram_reduction_pct"] > 90.0 or comparison["page_fault_drop"] > 0
    ), "Expected allocation / page-fault drop from O(N) list comprehension to O(1) register formula"
    assert comparison["base_regime"] in (
        HardwareBottleneckClassifier.MEMORY_ALLOCATION_THRASHING,
        HardwareBottleneckClassifier.PAGE_FAULT_BANDWIDTH_BOUND,
    ), f"Expected memory/page-fault regime for O(N) allocating workload, got {comparison['base_regime']}"
    assert (
        comparison["cand_regime"] == HardwareBottleneckClassifier.CPU_ALU_COMPUTE_BOUND
    ), f"Expected CPU_ALU_COMPUTE_BOUND for O(1) closed-form workload, got {comparison['cand_regime']}"
    assert "<REALTIME_HW_GRADIENT>" in comparison["textgrad_feedback"], "Missing <REALTIME_HW_GRADIENT> prompt block"

    print("\n[PASS] All real-time hardware telemetry & bottleneck classification assertions verified.")

    print("\n" + "=" * 78)
    print("NATIVE C++ LIVE WIN32 HARDWARE TELEMETRY & ASSEMBLY CHECK (g++ -O3)")
    print("=" * 78)

    CPP_BASE = (
        "#include <iostream>\n"
        "#include <vector>\n"
        "int main() {\n"
        "    const long long n = 8000000;\n"
        "    std::vector<long long> vals(n);\n"
        "    for (long long i = 0; i < n; ++i) vals[i] = i;\n"
        "    long long acc = 0;\n"
        "    for (long long i = 0; i < n; ++i) acc += vals[i];\n"
        "    std::cout << acc << \"\\n\";\n"
        "    return 0;\n"
        "}\n"
    )
    CPP_CAND = (
        "#include <iostream>\n"
        "int main() {\n"
        "    const long long n = 8000000;\n"
        "    long long acc = n * (n - 1) / 2;\n"
        "    std::cout << acc << \"\\n\";\n"
        "    return 0;\n"
        "}\n"
    )

    native_cmp = RealtimeHardwareProfiler.compare_live_native(
        CPP_BASE,
        CPP_CAND,
        lang="cpp",
        sample_interval_ms=1.5,
        timeout_s=20.0,
    )
    assert native_cmp["ok"], f"Native profiler failed: {native_cmp.get('error')}"
    assert native_cmp["parity_ok"] is True, "Native C++ stdout parity mismatch"
    assert native_cmp["base_sample_count"] > 0 and native_cmp["cand_sample_count"] > 0
    assert native_cmp["cycle_speedup"] > 10.0, f"Expected native cycle_speedup > 10.0x, got {native_cmp['cycle_speedup']}"
    assert native_cmp["page_fault_drop"] > 0, f"Expected native page_fault_drop > 0, got {native_cmp['page_fault_drop']}"
    assert native_cmp["base_asm_metrics"]["total_insns"] > 0
    assert native_cmp["cand_asm_metrics"]["total_insns"] > 0
    assert "<REALTIME_HW_GRADIENT>" in native_cmp["textgrad_feedback"]
    assert "<NATIVE_ASM_TELEMETRY>" in native_cmp["textgrad_feedback"]
    assert native_cmp["cand_regime"] == HardwareBottleneckClassifier.CPU_ALU_COMPUTE_BOUND, (
        f"Expected CPU_ALU_COMPUTE_BOUND for O(1) C++, got {native_cmp['cand_regime']}"
    )

    print(f"[Native Base Stream] {native_cmp['base_stream'].summary()}")
    print(f"[Native Cand Stream] {native_cmp['cand_stream'].summary()}")
    print(
        f"[Native Deltas]      cycle_speedup={native_cmp['cycle_speedup']:.2f}x | "
        f"rss_reduction={native_cmp['rss_reduction_pct']:.2f}% | "
        f"page_fault_drop={native_cmp['page_fault_drop']} | "
        f"regimes={native_cmp['base_regime']}->{native_cmp['cand_regime']}"
    )
    print(
        f"[Assembly Metrics]   base={native_cmp['base_asm_metrics']} | "
        f"cand={native_cmp['cand_asm_metrics']}"
    )
    print("\n[PASS] Native C++ compare_live_native assertions verified.")
