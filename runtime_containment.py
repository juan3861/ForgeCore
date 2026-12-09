#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
SOTA v7 — Pilar 3: Contenção de Runtime CPython via `sys.addaudithook`.

Fecha a brecha entre análise AST estática (`Estágio 0`) e execução host (`raw_subprocess`):
impede chamadas dinâmicas ofuscadas (`getattr(__builtins__, "op"+"en")(...)`), sockets,
subprocesses e manipulação via `ctypes` dentro do interpretador filho, 100% stdlib.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path
from typing import Dict, Iterable, List, Optional


_WRITE_FLAG_BITS = (
    getattr(os, "O_WRONLY", 1)
    | getattr(os, "O_RDWR", 2)
    | getattr(os, "O_APPEND", 8)
    | getattr(os, "O_CREAT", 256)
    | getattr(os, "O_TRUNC", 512)
)
_WRITE_MODES = ("w", "a", "x", "+")


class ContainmentError(PermissionError):
    """Violação da política de contenção `sys.addaudithook`."""


def _runtime_roots() -> List[Path]:
    out: List[Path] = []
    for attr in ("base_prefix", "prefix", "base_exec_prefix", "exec_prefix"):
        p = getattr(sys, attr, None)
        if p:
            try:
                out.append(Path(p).resolve())
            except Exception:
                pass
    try:
        out.append(Path(sys.executable).resolve().parent)
    except Exception:
        pass
    return list(dict.fromkeys(out))


def _under(path: Path, roots: Iterable[Path]) -> bool:
    for r in roots:
        try:
            path.relative_to(r)
            return True
        except ValueError:
            continue
    return False


def _norm(p: object) -> Optional[Path]:
    try:
        if isinstance(p, int):
            return None
        if isinstance(p, bytes):
            p = os.fsdecode(p)
        if not isinstance(p, (str, os.PathLike)):
            return None
        s = str(p)
        if s.lower() in ("nul", "/dev/null") or s.startswith("<"):
            return None
        return Path(s).resolve()
    except Exception:
        return None


def install_runtime_containment(
    fork_dir: str | Path,
    read_allow: Optional[Iterable[str | Path]] = None,
    write_allow_files: Optional[Iterable[str | Path]] = None,
    block_addaudithook: bool = True,
) -> Dict[str, object]:
    """Instala `sys.addaudithook` irremovível para o processo atual."""
    fork = Path(fork_dir).resolve()
    read_roots = _runtime_roots() + [fork] + [Path(p).resolve() for p in (read_allow or [])]
    write_roots = [fork]
    write_files = {Path(p).resolve() for p in (write_allow_files or [])}
    counters = {"open_read": 0, "open_write": 0, "import": 0, "fs": 0, "net": 0, "proc": 0, "ctypes": 0}

    def _hook(event: str, args: tuple) -> None:
        if event == "open":
            target = _norm(args[0]) if args else None
            if target is None:
                return
            mode = args[1] if len(args) > 1 else None
            flags = args[2] if len(args) > 2 else 0
            writing = bool(isinstance(mode, str) and any(c in mode for c in _WRITE_MODES))
            if isinstance(flags, int) and (flags & _WRITE_FLAG_BITS):
                writing = True
            if writing:
                if target in write_files or _under(target, write_roots):
                    return
                counters["open_write"] += 1
                raise ContainmentError(f"escrita bloqueada fora do fork: {target}")
            if not _under(target, read_roots):
                counters["open_read"] += 1
                raise ContainmentError(f"leitura bloqueada fora das raizes permitidas: {target}")
            return

        if event == "import":
            filename = args[1] if len(args) > 1 else None
            if filename is None:
                return
            target = _norm(filename)
            if target is not None and not _under(target, read_roots):
                counters["import"] += 1
                raise ContainmentError(f"import bloqueado fora das raizes permitidas: {target}")
            return

        if event in (
            "os.remove", "os.unlink", "os.rename", "os.replace", "os.rmdir",
            "os.mkdir", "os.chmod", "os.chown", "os.truncate", "os.link",
            "os.symlink", "os.utime",
        ):
            for a in args:
                target = _norm(a)
                if target is not None and not _under(target, write_roots):
                    counters["fs"] += 1
                    raise ContainmentError(f"mutacao de filesystem bloqueada: {event} -> {target}")
            return

        if event.startswith("socket."):
            counters["net"] += 1
            raise ContainmentError(f"rede bloqueada: {event}")

        if event in ("subprocess.Popen", "os.system", "os.exec", "os.posix_spawn", "os.spawn", "os.fork", "os.forkpty"):
            counters["proc"] += 1
            raise ContainmentError(f"processo bloqueado: {event}")

        if event.startswith("ctypes."):
            counters["ctypes"] += 1
            raise ContainmentError(f"ctypes bloqueado: {event}")

        if block_addaudithook and event == "sys.addaudithook":
            raise ContainmentError("instalacao de novos audit hooks bloqueada")

    sys.addaudithook(_hook)
    return {"fork": str(fork), "counters": counters}


def build_containment_preamble(
    fork_dir: str | Path,
    read_allow: Optional[Iterable[str | Path]] = None,
    write_allow_files: Optional[Iterable[str | Path]] = None,
) -> str:
    """Retorna bloco Python stdlib autônomo para injetar em subprocessos filhos."""
    roots = [str(Path(p).resolve()) for p in (read_allow or [])]
    wfiles = [str(Path(p).resolve()) for p in (write_allow_files or [])]
    fdir = str(Path(fork_dir).resolve())
    return (
        "import os as _os, sys as _sys\n"
        "from pathlib import Path as _Path\n"
        "def _am_install_containment():\n"
        "    _wb = getattr(_os,'O_WRONLY',1)|getattr(_os,'O_RDWR',2)|getattr(_os,'O_APPEND',8)|getattr(_os,'O_CREAT',256)|getattr(_os,'O_TRUNC',512)\n"
        "    _fork = _Path(" + repr(fdir) + ").resolve()\n"
        "    _rroots = []\n"
        "    for _a in ('base_prefix','prefix','base_exec_prefix','exec_prefix'):\n"
        "        _v = getattr(_sys, _a, None)\n"
        "        if _v:\n"
        "            try: _rroots.append(_Path(_v).resolve())\n"
        "            except Exception: pass\n"
        "    _rroots.append(_Path(_sys.executable).resolve().parent)\n"
        "    _rroots.append(_fork)\n"
        "    for _x in " + repr(roots) + ": _rroots.append(_Path(_x).resolve())\n"
        "    _wroots = [_fork]\n"
        "    _wfiles = {_Path(_x).resolve() for _x in " + repr(wfiles) + "}\n"
        "    def _under(p, rs):\n"
        "        for _r in rs:\n"
        "            try: p.relative_to(_r); return True\n"
        "            except ValueError: pass\n"
        "        return False\n"
        "    def _norm(p):\n"
        "        if isinstance(p, int): return None\n"
        "        try:\n"
        "            if isinstance(p, bytes): p = _os.fsdecode(p)\n"
        "            _s = str(p)\n"
        "            if _s.lower() in ('nul','/dev/null') or _s.startswith('<'): return None\n"
        "            return _Path(_s).resolve()\n"
        "        except Exception: return None\n"
        "    def _hk(ev, args):\n"
        "        if ev == 'open' and args:\n"
        "            _t = _norm(args[0])\n"
        "            if _t is None: return\n"
        "            _m = args[1] if len(args)>1 else None\n"
        "            _f = args[2] if len(args)>2 else 0\n"
        "            _wr = bool(isinstance(_m,str) and any(c in _m for c in ('w','a','x','+')))\n"
        "            if isinstance(_f,int) and (_f & _wb): _wr = True\n"
        "            if _wr:\n"
        "                if _t in _wfiles or _under(_t, _wroots): return\n"
        "                raise PermissionError(f'Containment write blocked: {_t}')\n"
        "            if not _under(_t, _rroots): raise PermissionError(f'Containment read blocked: {_t}')\n"
        "        elif ev == 'import' and len(args)>1 and args[1] is not None:\n"
        "            _t = _norm(args[1])\n"
        "            if _t is not None and not _under(_t, _rroots): raise PermissionError(f'Containment import blocked: {_t}')\n"
        "        elif ev in ('os.remove','os.unlink','os.rename','os.replace','os.rmdir','os.mkdir','os.chmod','os.chown','os.truncate','os.link','os.symlink','os.utime'):\n"
        "            for _a in args:\n"
        "                _t = _norm(_a)\n"
        "                if _t is not None and not _under(_t, _wroots): raise PermissionError(f'Containment fs blocked: {ev}')\n"
        "        elif ev.startswith('socket.') or ev.startswith('ctypes.') or ev in ('subprocess.Popen','os.system','os.exec','os.posix_spawn','os.spawn','os.fork','os.forkpty','sys.addaudithook'):\n"
        "            raise PermissionError(f'Containment blocked: {ev}')\n"
        "    _sys.addaudithook(_hk)\n"
        "_am_install_containment()\n"
    )
