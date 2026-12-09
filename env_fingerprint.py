#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Impressão digital do ambiente que produziu um veredito.

Por que isto existe: o juiz decide por medição, e medição depende do compilador, da
versão do Python e do host. Um veredito sem a marca do ambiente que o produziu não é
reproduzível — é só um número com data.

O que NÃO se promete: o mesmo número em outra máquina. O relógio muda, a carga muda, a
CPU muda. O que se promete é o mesmo **veredito** (aprovado/reprovado e por quê), e para
isso é preciso saber quando o ambiente deixou de ser o mesmo.

Custo: `--version` de cada compilador + tamanho do binário. Não faz hash de 100MB — a
string de versão é o sinal que importa, e o tamanho pega troca de build silenciosa.
"""

import hashlib
import json
import os
import platform
import subprocess
import sys
from typing import Dict, List, Optional

LOCK_NAME = "ENVIRONMENT.lock.json"


def _version_of(binary: str, args: List[str]) -> str:
    try:
        p = subprocess.run([binary] + args, capture_output=True, text=True, timeout=20)
        out = (p.stdout or p.stderr or "").strip().splitlines()
        return out[0].strip() if out else ""
    except (OSError, subprocess.SubprocessError):
        return ""


def _tool(name: str, path: Optional[str], args: List[str]) -> Dict:
    if not path or not os.path.exists(path):
        return {"name": name, "present": False}
    try:
        st = os.stat(path)
        size = st.st_size
    except OSError:
        size = -1
    return {
        "name": name,
        "present": True,
        "path": os.path.abspath(path),
        "size": size,
        "version": _version_of(path, args),
    }


def collect(manifest_path: str = "manifest.json") -> Dict:
    """Retrato do ambiente. Só o que pode mudar um veredito."""
    import shutil as _sh

    from native_verifier import resolve_rustc  # import tardio: evita ciclo

    cc = os.environ.get("FORGECORE_CC")
    if not (cc and os.path.exists(cc)):
        cc = _sh.which("clang") or _sh.which("gcc")
        try:
            with open(manifest_path, "r", encoding="utf-8") as f:
                declared = (json.load(f).get("native_toolchain") or {}).get("cc")
            if declared and os.path.exists(declared):
                cc = declared
        except (OSError, ValueError):
            pass

    tools = [
        _tool("clang", cc, ["--version"]),
        _tool("rustc", resolve_rustc(), ["--version"]),
    ]

    man_hash = ""
    try:
        with open(manifest_path, "rb") as f:
            man_hash = hashlib.sha256(f.read()).hexdigest()[:16]
    except OSError:
        pass

    return {
        "python": sys.version.split()[0],
        "platform": platform.platform(),
        "machine": platform.machine(),
        "cpu_count": os.cpu_count(),
        "manifest_sha256_16": man_hash,
        "tools": tools,
    }


def fingerprint_id(env: Dict = None) -> str:
    """Hash curto e estável do ambiente — vai em cada veredito."""
    env = env or collect()
    canon = json.dumps(env, sort_keys=True, ensure_ascii=False)
    return hashlib.sha256(canon.encode("utf-8")).hexdigest()[:12]


_CACHE: Dict[str, str] = {}


def current_id() -> str:
    """Fingerprint do processo atual, calculado uma vez.

    `collect()` sobe dois subprocessos (`clang --version`, `rustc --version`); fazer
    isso a cada veredito custaria ~250ms por chamada num laço que roda centenas de
    vezes. O ambiente não muda no meio de uma execução.
    """
    if "id" not in _CACHE:
        _CACHE["id"] = fingerprint_id()
    return _CACHE["id"]


def save_lock(path: str = LOCK_NAME, manifest_path: str = "manifest.json") -> Dict:
    env = collect(manifest_path)
    payload = {"fingerprint": fingerprint_id(env), "environment": env}
    with open(path, "w", encoding="utf-8") as f:
        json.dump(payload, f, indent=2, ensure_ascii=False, sort_keys=True)
    return payload


def load_lock(path: str = LOCK_NAME) -> Optional[Dict]:
    try:
        with open(path, "r", encoding="utf-8") as f:
            d = json.load(f)
        return d if isinstance(d, dict) else None
    except (OSError, ValueError):
        return None


def compare(path: str = LOCK_NAME, manifest_path: str = "manifest.json") -> List[str]:
    """Lista de divergências. Vazio = ambiente igual ao congelado.

    Não tenta decidir se a divergência é grave: qualquer mudança em compilador ou
    versão do Python invalida comparação com medições anteriores, e quem lê decide.
    """
    lock = load_lock(path)
    if not lock:
        return ["sem ambiente congelado (rode tests/check_environment.py --lock)"]
    atual = collect(manifest_path)
    antigo = lock.get("environment") or {}
    difs = []

    for campo in ("python", "platform", "machine", "cpu_count", "manifest_sha256_16"):
        if antigo.get(campo) != atual.get(campo):
            difs.append(f"{campo}: {antigo.get(campo)!r} -> {atual.get(campo)!r}")

    por_nome = {t.get("name"): t for t in (antigo.get("tools") or [])}
    for t in atual.get("tools") or []:
        velho = por_nome.get(t.get("name")) or {}
        if bool(velho.get("present")) != bool(t.get("present")):
            difs.append(f"{t.get('name')}: presença {velho.get('present')} -> {t.get('present')}")
            continue
        if not t.get("present"):
            continue
        if velho.get("version") != t.get("version"):
            difs.append(f"{t.get('name')}: versão {velho.get('version')!r} -> {t.get('version')!r}")
        if velho.get("size") != t.get("size"):
            difs.append(f"{t.get('name')}: tamanho {velho.get('size')} -> {t.get('size')}")
    return difs
