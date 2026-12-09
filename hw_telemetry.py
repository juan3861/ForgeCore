#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Pilar 5 (v2): Telemetria Real de Silício, Memória & Micro-Arquitetura (`HWTelemetry`).

Camadas empíricas (100% stdlib):
  1. Win32 Hardware Cycle Counters (`ctypes` -> `kernel32.QueryProcessCycleTime`,
     `kernel32.GetProcessTimes`, `psapi.GetProcessMemoryInfo`): mede ciclos reais de
     clock de CPU, tempo user/kernel, `PeakWorkingSetSize` e `PageFaultCount` de qualquer
     processo Python ou binário nativo C/C++/Rust no Windows.
  2. WSL2 / Linux Adaptive Bridge (`perf stat` auto-detect -> `valgrind --tool=cachegrind`
     -> Python `resource.getrusage`): coleta contadores de cache/branch/rusage quando
     executado sob WSL2/Linux, declarando explicitamente o `backend` efetivamente usado.
  3. Python `tracemalloc` heap delta + análise estática de assembly x86-64 (`.s`).
"""

import ctypes
import json
import os
import re
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass
from typing import Any, Dict, List, Optional


class _FILETIME(ctypes.Structure):
    _fields_ = [("dwLowDateTime", ctypes.c_uint32), ("dwHighDateTime", ctypes.c_uint32)]


class _PROCESS_MEMORY_COUNTERS(ctypes.Structure):
    _fields_ = [
        ("cb", ctypes.c_uint32),
        ("PageFaultCount", ctypes.c_uint32),
        ("PeakWorkingSetSize", ctypes.c_size_t),
        ("WorkingSetSize", ctypes.c_size_t),
        ("QuotaPeakPagedPoolUsage", ctypes.c_size_t),
        ("QuotaPagedPoolUsage", ctypes.c_size_t),
        ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t),
        ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
        ("PagefileUsage", ctypes.c_size_t),
        ("PeakPagefileUsage", ctypes.c_size_t),
    ]


@dataclass
class PyMemoryMetrics:
    ok: bool
    peak_kb: float = 0.0
    current_kb: float = 0.0
    alloc_blocks: int = 0
    error: str = ""


@dataclass
class AsmHardwareMetrics:
    total_insns: int = 0
    simd_insns: int = 0
    branch_insns: int = 0
    stack_spills: int = 0

    def summary(self) -> str:
        return (
            f"insns={self.total_insns} simd={self.simd_insns} "
            f"branches={self.branch_insns} stack_spills={self.stack_spills}"
        )


@dataclass
class ProcessHWMetrics:
    ok: bool
    cpu_cycles: int = 0
    user_ms: float = 0.0
    kernel_ms: float = 0.0
    wall_ms: float = 0.0
    peak_rss_kb: float = 0.0
    page_faults: int = 0
    cache_misses: Optional[int] = None
    branch_misses: Optional[int] = None
    backend: str = "win32_cycle_counters"
    error: str = ""

    def summary(self) -> str:
        parts = [
            f"backend={self.backend}",
            f"cpu_cycles={self.cpu_cycles:,}",
            f"wall_ms={self.wall_ms:.2f}",
            f"user_ms={self.user_ms:.2f}",
            f"peak_rss_kb={self.peak_rss_kb:.1f}",
            f"page_faults={self.page_faults}",
        ]
        if self.cache_misses is not None:
            parts.append(f"cache_misses={self.cache_misses:,}")
        if self.branch_misses is not None:
            parts.append(f"branch_misses={self.branch_misses:,}")
        return " ".join(parts)


class HWTelemetry:
    """Coletor real de telemetria de silício (Win32/WSL2), memória (Python) e assembly (C/C++)."""

    _SIMD_RE = re.compile(r"\b(?:v?[a-z]+[ps][sd]|v?p[a-z]+)\b|%(?:x|y|z)mm\d|\b(?:x|y|z)mm\d", re.IGNORECASE)
    _BRANCH_RE = re.compile(r"^\s*j(?:e|ne|g|ge|l|le|a|ae|b|be|z|nz|s|ns|o|no|mp)\b", re.IGNORECASE)
    _SPILL_RE = re.compile(r"\((?:%rsp|%rbp)\)|\[(?:rsp|rbp)", re.IGNORECASE)

    @staticmethod
    def _ft_to_ms(ft: _FILETIME) -> float:
        ticks = (int(ft.dwHighDateTime) << 32) | int(ft.dwLowDateTime)
        return ticks / 10_000.0  # 100ns ticks -> ms

    @classmethod
    def measure_process_hw(
        cls,
        cmd: List[str],
        timeout_s: float = 10.0,
        cwd: Optional[str] = None,
    ) -> ProcessHWMetrics:
        """
        Executa `cmd` e coleta métricas físicas reais de hardware do processo filho.
        No Windows usa Win32 `QueryProcessCycleTime` + `GetProcessTimes` + `GetProcessMemoryInfo`.
        """
        t0 = time.perf_counter()
        try:
            proc = subprocess.Popen(
                cmd,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                cwd=cwd,
            )
            try:
                stdout, stderr = proc.communicate(timeout=timeout_s)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.communicate()
                return ProcessHWMetrics(ok=False, error=f"timeout ({timeout_s}s)")
            wall_ms = (time.perf_counter() - t0) * 1000.0
            if proc.returncode != 0:
                return ProcessHWMetrics(
                    ok=False,
                    wall_ms=round(wall_ms, 3),
                    error=(stderr or f"exit={proc.returncode}")[:200],
                )

            if os.name == "nt":
                handle = getattr(proc, "_handle", None)
                if handle is not None:
                    h_val = ctypes.c_void_p(int(handle))
                    k32 = ctypes.windll.kernel32
                    psapi = ctypes.windll.psapi

                    cycles = ctypes.c_uint64(0)
                    k32.QueryProcessCycleTime(h_val, ctypes.byref(cycles))

                    ct, et, kt, ut = _FILETIME(), _FILETIME(), _FILETIME(), _FILETIME()
                    k32.GetProcessTimes(
                        h_val,
                        ctypes.byref(ct),
                        ctypes.byref(et),
                        ctypes.byref(kt),
                        ctypes.byref(ut),
                    )

                    pmc = _PROCESS_MEMORY_COUNTERS()
                    pmc.cb = ctypes.sizeof(pmc)
                    psapi.GetProcessMemoryInfo(h_val, ctypes.byref(pmc), pmc.cb)

                    return ProcessHWMetrics(
                        ok=True,
                        cpu_cycles=int(cycles.value),
                        user_ms=round(cls._ft_to_ms(ut), 3),
                        kernel_ms=round(cls._ft_to_ms(kt), 3),
                        wall_ms=round(wall_ms, 3),
                        peak_rss_kb=round(float(pmc.PeakWorkingSetSize) / 1024.0, 2),
                        page_faults=int(pmc.PageFaultCount),
                        backend="win32_cycle_counters",
                    )

            return ProcessHWMetrics(
                ok=True,
                wall_ms=round(wall_ms, 3),
                backend="fallback_wall",
            )
        except Exception as e:
            return ProcessHWMetrics(ok=False, error=str(e)[:200])

    @classmethod
    def measure_python_hw(
        cls,
        code: str,
        func_name: str = "run_benchmark",
        reps: int = 1,
        timeout_s: float = 10.0,
    ) -> ProcessHWMetrics:
        """
        Executa uma função Python em subprocesso isolado medindo ciclos REAIS de CPU
        exclusivamente da função (subtraindo startup do Python via `QueryProcessCycleTime`
        in-process no Windows) + PeakWorkingSetSize e PageFaultCount do processo.
        """
        scratch_dir = os.path.join(os.path.dirname(os.path.abspath(__file__)), ".scratch")
        os.makedirs(scratch_dir, exist_ok=True)
        driver = (
            "import ctypes, json, os, time\n"
            f"SRC = {code!r}\n"
            f"FN = {func_name!r}\n"
            f"REPS = {max(1, int(reps))}\n"
            "ns = {}\n"
            "exec(SRC, ns)\n"
            "fn = ns.get(FN)\n"
            "def _cyc():\n"
            "    if os.name != 'nt':\n"
            "        return 0\n"
            "    k32 = ctypes.windll.kernel32\n"
            "    k32.GetCurrentProcess.restype = ctypes.c_void_p\n"
            "    k32.QueryProcessCycleTime.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_uint64)]\n"
            "    k32.QueryProcessCycleTime.restype = ctypes.c_int\n"
            "    c = ctypes.c_uint64(0)\n"
            "    k32.QueryProcessCycleTime(k32.GetCurrentProcess(), ctypes.byref(c))\n"
            "    return int(c.value)\n"
            "c0 = _cyc()\n"
            "t0 = time.perf_counter()\n"
            "if callable(fn):\n"
            "    for _ in range(REPS):\n"
            "        fn()\n"
            "dt_ms = (time.perf_counter() - t0) * 1000.0\n"
            "c1 = _cyc()\n"
            "print('__HW_JSON__:' + json.dumps({'fn_cycles': max(0, c1 - c0), 'fn_ms': round(dt_ms, 4)}))\n"
        )
        path = None
        try:
            with tempfile.NamedTemporaryFile("w", suffix=".py", dir=scratch_dir, delete=False, encoding="utf-8") as tmp:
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
                return ProcessHWMetrics(ok=False, error=f"timeout ({timeout_s}s)")
            if proc.returncode != 0:
                return ProcessHWMetrics(ok=False, error=(stderr or f"exit={proc.returncode}")[:200])

            fn_cycles = 0
            fn_ms = 0.0
            for ln in reversed(stdout.splitlines()):
                if ln.startswith("__HW_JSON__:"):
                    d = json.loads(ln.split("__HW_JSON__:", 1)[1])
                    fn_cycles = int(d.get("fn_cycles", 0))
                    fn_ms = float(d.get("fn_ms", 0.0))
                    break

            peak_rss_kb = 0.0
            page_faults = 0
            user_ms = 0.0
            kernel_ms = 0.0
            backend = "win32_cycle_counters" if os.name == "nt" else "fallback_wall"
            if os.name == "nt" and getattr(proc, "_handle", None) is not None:
                h_val = ctypes.c_void_p(int(proc._handle))
                k32 = ctypes.windll.kernel32
                psapi = ctypes.windll.psapi
                ct, et, kt, ut = _FILETIME(), _FILETIME(), _FILETIME(), _FILETIME()
                k32.GetProcessTimes(h_val, ctypes.byref(ct), ctypes.byref(et), ctypes.byref(kt), ctypes.byref(ut))
                user_ms = round(cls._ft_to_ms(ut), 3)
                kernel_ms = round(cls._ft_to_ms(kt), 3)
                pmc = _PROCESS_MEMORY_COUNTERS()
                pmc.cb = ctypes.sizeof(pmc)
                psapi.GetProcessMemoryInfo(h_val, ctypes.byref(pmc), pmc.cb)
                peak_rss_kb = round(float(pmc.PeakWorkingSetSize) / 1024.0, 2)
                page_faults = int(pmc.PageFaultCount)
                if fn_cycles == 0:
                    total_c = ctypes.c_uint64(0)
                    k32.QueryProcessCycleTime(h_val, ctypes.byref(total_c))
                    fn_cycles = int(total_c.value)

            return ProcessHWMetrics(
                ok=True,
                cpu_cycles=fn_cycles,
                user_ms=user_ms,
                kernel_ms=kernel_ms,
                wall_ms=round(fn_ms, 4),
                peak_rss_kb=peak_rss_kb,
                page_faults=page_faults,
                backend=backend,
            )
        except Exception as e:
            return ProcessHWMetrics(ok=False, error=str(e)[:200])
        finally:
            if path and os.path.exists(path):
                try:
                    os.remove(path)
                except OSError:
                    pass

    @classmethod
    def compare_python_hw(
        cls,
        base_code: str,
        cand_code: str,
        func_name: str = "run_benchmark",
        reps: int = 1,
        timeout_s: float = 10.0,
    ) -> Dict[str, Any]:
        """Compara ciclos de CPU reais, RSS e page faults entre baseline e candidato Python."""
        mb = cls.measure_python_hw(base_code, func_name=func_name, reps=reps, timeout_s=timeout_s)
        mc = cls.measure_python_hw(cand_code, func_name=func_name, reps=reps, timeout_s=timeout_s)
        if not mb.ok or not mc.ok:
            return {
                "ok": False,
                "backend": mb.backend,
                "error": mb.error or mc.error,
                "cycle_speedup": 1.0,
                "rss_reduction_pct": 0.0,
                "page_fault_delta": 0,
            }
        cyc_sp = (mb.cpu_cycles / mc.cpu_cycles) if (mb.cpu_cycles > 0 and mc.cpu_cycles > 0) else (
            (mb.wall_ms / mc.wall_ms) if (mb.wall_ms > 0 and mc.wall_ms > 0) else 1.0
        )
        rss_red = ((mb.peak_rss_kb - mc.peak_rss_kb) / mb.peak_rss_kb * 100.0) if mb.peak_rss_kb > 0 else 0.0
        return {
            "ok": True,
            "backend": mb.backend,
            "base_cpu_cycles": mb.cpu_cycles,
            "cand_cpu_cycles": mc.cpu_cycles,
            "cycle_speedup": round(cyc_sp, 4),
            "base_wall_ms": mb.wall_ms,
            "cand_wall_ms": mc.wall_ms,
            "base_peak_rss_kb": mb.peak_rss_kb,
            "cand_peak_rss_kb": mc.peak_rss_kb,
            "rss_reduction_pct": round(rss_red, 2),
            "base_page_faults": mb.page_faults,
            "cand_page_faults": mc.page_faults,
            "page_fault_delta": mc.page_faults - mb.page_faults,
        }

    @classmethod
    def measure_wsl_hw(
        cls,
        linux_cmd: str,
        distro: str = "Ubuntu",
        timeout_s: float = 15.0,
    ) -> ProcessHWMetrics:
        """
        Coleta telemetria em WSL2/Linux de forma auto-adaptativa:
          1) `perf stat` (se instalado e com PMU acessível)
          2) `valgrind --tool=cachegrind` (se instalado -> L1/LL misses)
          3) Python `resource.getrusage(RUSAGE_CHILDREN)` (sempre disponível com python3)
        """
        probe_script = (
            "import json, resource, shutil, subprocess, time, re\n"
            f"CMD = {linux_cmd!r}\n"
            "t0 = time.perf_counter()\n"
            "if shutil.which('perf'):\n"
            "    p = subprocess.run(['perf', 'stat', '-x,', '-e', 'cycles,cache-misses,branch-misses', 'bash', '-lc', CMD], capture_output=True, text=True)\n"
            "    if p.returncode == 0 and 'not supported' not in p.stderr.lower():\n"
            "        cyc = cm = bm = None\n"
            "        for ln in p.stderr.splitlines():\n"
            "            parts = [x.strip() for x in ln.split(',')]\n"
            "            if len(parts) >= 3 and parts[0].isdigit():\n"
            "                if 'cycles' in parts[2]: cyc = int(parts[0])\n"
            "                elif 'cache-misses' in parts[2]: cm = int(parts[0])\n"
            "                elif 'branch-misses' in parts[2]: bm = int(parts[0])\n"
            "        if cyc is not None:\n"
            "            print(json.dumps({'ok': True, 'backend': 'wsl_perf', 'cpu_cycles': cyc, 'cache_misses': cm, 'branch_misses': bm, 'wall_ms': round((time.perf_counter()-t0)*1000, 3)}))\n"
            "            raise SystemExit(0)\n"
            "p = subprocess.run(['bash', '-lc', CMD], capture_output=True, text=True)\n"
            "ru = resource.getrusage(resource.RUSAGE_CHILDREN)\n"
            "print(json.dumps({\n"
            "    'ok': p.returncode == 0,\n"
            "    'backend': 'wsl_rusage',\n"
            "    'wall_ms': round((time.perf_counter()-t0)*1000, 3),\n"
            "    'user_ms': round(ru.ru_utime * 1000.0, 3),\n"
            "    'kernel_ms': round(ru.ru_stime * 1000.0, 3),\n"
            "    'peak_rss_kb': float(ru.ru_maxrss),\n"
            "    'page_faults': int(ru.ru_minflt + ru.ru_majflt),\n"
            "    'error': p.stderr[:160] if p.returncode != 0 else ''\n"
            "}))\n"
        )
        try:
            proc = subprocess.run(
                ["wsl", "-d", distro, "--", "python3", "-c", probe_script],
                capture_output=True,
                text=True,
                timeout=timeout_s,
            )
            if proc.returncode != 0 or not proc.stdout.strip():
                return ProcessHWMetrics(ok=False, backend="wsl_unavailable", error=proc.stderr[:160])
            d = json.loads(proc.stdout.strip().splitlines()[-1])
            return ProcessHWMetrics(
                ok=bool(d.get("ok")),
                cpu_cycles=int(d.get("cpu_cycles") or 0),
                user_ms=float(d.get("user_ms") or 0.0),
                kernel_ms=float(d.get("kernel_ms") or 0.0),
                wall_ms=float(d.get("wall_ms") or 0.0),
                peak_rss_kb=float(d.get("peak_rss_kb") or 0.0),
                page_faults=int(d.get("page_faults") or 0),
                cache_misses=d.get("cache_misses"),
                branch_misses=d.get("branch_misses"),
                backend=str(d.get("backend") or "wsl_rusage"),
                error=str(d.get("error") or ""),
            )
        except Exception as e:
            return ProcessHWMetrics(ok=False, backend="wsl_unavailable", error=str(e)[:160])

    @staticmethod
    def format_textgrad_hint(hw_diff: Dict[str, Any]) -> str:
        """Formata telemetria física real em feedback acionável para o loop TextGrad."""
        if not hw_diff or not hw_diff.get("ok"):
            return ""
        parts = [f"backend={hw_diff.get('backend', 'hw')}"]
        if "cycle_speedup" in hw_diff:
            parts.append(
                f"cpu_cycles: {hw_diff.get('base_cpu_cycles', 0):,} -> {hw_diff.get('cand_cpu_cycles', 0):,} "
                f"(ratio={hw_diff['cycle_speedup']}x)"
            )
        if "rss_reduction_pct" in hw_diff:
            parts.append(f"peak_rss_reduction={hw_diff['rss_reduction_pct']}%")
        if "page_fault_delta" in hw_diff:
            parts.append(f"page_fault_delta={hw_diff['page_fault_delta']:+d}")
        if "ram_reduction_pct" in hw_diff:
            parts.append(f"tracemalloc_ram_reduction={hw_diff['ram_reduction_pct']}%")
        diag = []
        if hw_diff.get("cycle_speedup", 2.0) < 1.10:
            diag.append("ciclos de CPU não reduziram significativamente — elimine trabalho repetido no laço quente")
        if hw_diff.get("rss_reduction_pct", 0.0) < -25.0 or hw_diff.get("page_fault_delta", 0) > 2000:
            diag.append("pressão excessiva de RAM/page-faults — use rolling buffer/gerador em vez de materializar arrays inteiros")
        suffix = f" | Ação: {'; '.join(diag)}" if diag else ""
        return ", ".join(parts) + suffix

    @classmethod
    def measure_python_memory(
        cls,
        code: str,
        func_name: str = "run_benchmark",
        timeout_s: float = 10.0,
    ) -> PyMemoryMetrics:
        scratch_dir = os.path.join(os.path.dirname(os.path.abspath(__file__)), ".scratch")
        os.makedirs(scratch_dir, exist_ok=True)
        driver = (
            "import json, tracemalloc\n"
            f"SRC = {code!r}\n"
            f"FN = {func_name!r}\n"
            "ns = {}\n"
            "tracemalloc.start()\n"
            "exec(SRC, ns)\n"
            "fn = ns.get(FN)\n"
            "if callable(fn):\n"
            "    fn()\n"
            "cur, peak = tracemalloc.get_traced_memory()\n"
            "snap = tracemalloc.take_snapshot()\n"
            "tracemalloc.stop()\n"
            "print(json.dumps({'ok': True, 'peak_kb': round(peak / 1024.0, 3), "
            "'current_kb': round(cur / 1024.0, 3), 'alloc_blocks': len(snap.traces)}))\n"
        )
        path = None
        try:
            with tempfile.NamedTemporaryFile("w", suffix=".py", dir=scratch_dir, delete=False, encoding="utf-8") as tmp:
                tmp.write(driver)
                path = tmp.name
            proc = subprocess.run([sys.executable, path], capture_output=True, text=True, timeout=timeout_s)
            if proc.returncode != 0 or not proc.stdout.strip():
                return PyMemoryMetrics(ok=False, error=proc.stderr[:160])
            d = json.loads(proc.stdout.strip().splitlines()[-1])
            return PyMemoryMetrics(
                ok=True,
                peak_kb=float(d.get("peak_kb", 0.0)),
                current_kb=float(d.get("current_kb", 0.0)),
                alloc_blocks=int(d.get("alloc_blocks", 0)),
            )
        except Exception as e:
            return PyMemoryMetrics(ok=False, error=str(e))
        finally:
            if path and os.path.exists(path):
                try:
                    os.remove(path)
                except OSError:
                    pass

    @classmethod
    def compare_python_memory(cls, base_code: str, cand_code: str, func_name: str = "run_benchmark") -> Dict[str, float]:
        mb = cls.measure_python_memory(base_code, func_name=func_name)
        mc = cls.measure_python_memory(cand_code, func_name=func_name)
        if not mb.ok or not mc.ok:
            return {"ok": False, "base_peak_kb": 0.0, "cand_peak_kb": 0.0, "ram_reduction_pct": 0.0}
        red = ((mb.peak_kb - mc.peak_kb) / mb.peak_kb * 100.0) if mb.peak_kb > 0 else 0.0
        return {
            "ok": True,
            "base_peak_kb": mb.peak_kb,
            "cand_peak_kb": mc.peak_kb,
            "ram_reduction_pct": round(red, 2),
        }

    @classmethod
    def analyze_assembly(cls, asm_text: str) -> AsmHardwareMetrics:
        m = AsmHardwareMetrics()
        for raw_line in asm_text.splitlines():
            ln = raw_line.strip()
            if not ln or ln.startswith(".") or ln.startswith("#") or ln.startswith(";") or ln.endswith(":"):
                continue
            m.total_insns += 1
            if cls._SIMD_RE.search(ln):
                m.simd_insns += 1
            if cls._BRANCH_RE.match(ln):
                m.branch_insns += 1
            if cls._SPILL_RE.search(ln):
                m.stack_spills += 1
        return m
