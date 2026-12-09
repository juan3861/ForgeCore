#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Teto de memória para processos-filho, sem dependência externa.

Tentativa 1 (Job Object do Windows com JOB_OBJECT_LIMIT_PROCESS_MEMORY) foi descartada:
quando o filho estoura o limite, a alocação não falha — o processo trava paginando
(medido: 600 MB sob teto de 256 MB pendurou por mais de 8s em vez de levantar
MemoryError). Um teto que transforma falha rápida em travamento é pior que não ter teto.

Solução adotada: supervisão ativa de RSS no processo-pai. Uma thread lê o working set
a cada 50 ms e mata o filho ao ultrapassar o teto. Determinístico, rápido e com
mensagem de erro clara.
"""

import os
import threading
import time

_IS_WIN = os.name == "nt"

if _IS_WIN:
    import ctypes
    from ctypes import wintypes

    class _PMC(ctypes.Structure):
        _fields_ = [
            ("cb", wintypes.DWORD),
            ("PageFaultCount", wintypes.DWORD),
            ("PeakWorkingSetSize", ctypes.c_size_t),
            ("WorkingSetSize", ctypes.c_size_t),
            ("QuotaPeakPagedPoolUsage", ctypes.c_size_t),
            ("QuotaPagedPoolUsage", ctypes.c_size_t),
            ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t),
            ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
            ("PagefileUsage", ctypes.c_size_t),
            ("PeakPagefileUsage", ctypes.c_size_t),
        ]

    _PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
    _psapi = ctypes.WinDLL("psapi", use_last_error=True)
    _k32 = ctypes.WinDLL("kernel32", use_last_error=True)


def process_rss_mb(pid: int):
    """Working set do processo em MB, ou None se não der para ler."""
    if _IS_WIN:
        handle = _k32.OpenProcess(_PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
        if not handle:
            return None
        try:
            pmc = _PMC()
            pmc.cb = ctypes.sizeof(pmc)
            if not _psapi.GetProcessMemoryInfo(handle, ctypes.byref(pmc), pmc.cb):
                return None
            return pmc.WorkingSetSize / (1024 * 1024)
        finally:
            _k32.CloseHandle(handle)

    try:
        with open(f"/proc/{pid}/status", "r", encoding="utf-8") as f:
            for line in f:
                if line.startswith("VmRSS:"):
                    return int(line.split()[1]) / 1024.0
    except OSError:
        return None
    return None


class MemoryWatcher:
    """Mata o filho se o working set passar do teto. Uso: start(); ...; stop()."""

    def __init__(self, proc, limit_mb, interval_s: float = 0.05):
        self.proc = proc
        self.limit_mb = int(limit_mb or 0)
        self.interval_s = interval_s
        self.exceeded_mb = None
        self.peak_mb = 0.0
        self._stop = threading.Event()
        self._thread = None

    def start(self):
        if self.limit_mb <= 0:
            return self
        self._thread = threading.Thread(target=self._loop, daemon=True)
        self._thread.start()
        return self

    def _loop(self):
        while not self._stop.is_set():
            if self.proc.poll() is not None:
                return
            rss = process_rss_mb(self.proc.pid)
            if rss is not None:
                self.peak_mb = max(self.peak_mb, rss)
                if rss > self.limit_mb:
                    self.exceeded_mb = rss
                    try:
                        self.proc.kill()
                    except Exception:
                        pass
                    return
            self._stop.wait(self.interval_s)

    def stop(self):
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=2.0)
        return self
