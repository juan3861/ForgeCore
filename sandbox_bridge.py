#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Ponte ForgeCore ⇄ TITAN_HYPERION_OMEGA: execução isolada de código não confiável.

O problema que resolve: o juiz executa candidatos sem isolamento — Python por
subprocess, C como binário nativo com acesso total ao host. A campanha adversarial
provou que candidatos trapaceiam; a mesma superfície permitiria candidatos maliciosos.

A ponte roda a fase de CORRETUDE dentro do jail bwrap da TITAN (WSL2 + /dev/shm,
prova de airgap medida no hyperion_latest_proof.json) e deixa a fase de TEMPO crua no
host — o jail corromperia a medição, que é o único ativo inegociável do ForgeCore.

Escada (herdada da TITAN LocalCore):
    T1  LOCAL_T1_WSL2_BWRAP_RAMDISK  — provado; ~1,5-4,2s por sessão (ingest incluso)
    T2  LOCAL_T2_WINDOWS_SANDBOX_WSB — pesado; para lotes offline, não o laço quente
    T3  raw subprocess               — comportamento atual; DECLARADO no veredito

Zero dependência dura: a TITAN é opcional. Se o caminho não existir, a escada cai em
T3 e o veredito carrega `raw_subprocess` — nenhuma mentira sobre o nível de isolamento.
"""

import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Dict, List, Optional

TITAN_ROOT = Path(r"F:\TITAN_HYPERION_OMEGA")

# Níveis de isolamento, do mais forte ao mais fraco. O veredito carrega a string.
ISO_BWRAP = "bwrap_ramdisk"
ISO_WSB = "windows_sandbox"
ISO_RAW = "raw_subprocess"


_TITAN_ENG_CACHE = None


def _titan_engine():
    """Import tardio da LocalCoreEngine (cacheado); None se a TITAN não existir na máquina."""
    global _TITAN_ENG_CACHE
    if _TITAN_ENG_CACHE is not None:
        return _TITAN_ENG_CACHE
    eng_dir = TITAN_ROOT / "engines"
    if not (eng_dir / "local_core.py").exists():
        return None
    if str(eng_dir) not in sys.path:
        sys.path.insert(0, str(eng_dir))
    try:
        from local_core import LocalCoreEngine  # noqa: E402
        _TITAN_ENG_CACHE = LocalCoreEngine()
        return _TITAN_ENG_CACHE
    except Exception:
        return None


def detect_ladder() -> List[str]:
    """Escada de isolamento disponível NESTE ambiente, em ordem de preferência.

    Nota: dentro do WorkBuddy, `wsl.exe` costuma estar bloqueado pela camada de
    segurança — o T1 então só é alcançável quando a suíte roda nativamente. A
    detecção é barata e falha fechado: qualquer dúvida, cai para o próximo nível.
    """
    ladder = []
    eng = _titan_engine()
    if eng is not None and eng.is_wsl_bwrap_ready():
        ladder.append(ISO_BWRAP)
    wsb_host = Path(r"C:\Windows\System32\WindowsSandbox.exe")
    if wsb_host.exists():
        ladder.append(ISO_WSB)
    ladder.append(ISO_RAW)  # sempre disponível
    return ladder


# ---------------------------------------------------------------- T1: bwrap
_DRIVER_PY = r'''
import json, subprocess, sys, os, shutil

# Roda DENTRO do jail, em /workspace. As saídas NÃO podem ir para arquivo — o
# /dev/shm evapora no cleanup da TITAN e a prova de corretude morreria junto.
# Tudo volta pelo stdout, que atravessa: driver -> entry -> bwrap -> wsl -> host.
tests = json.load(open("_tests_index.json"))
prog = tests[0]["prog"] if tests else ""
if prog.endswith(".cpp") or prog.endswith(".cc") or prog.endswith(".c"):
    comp = subprocess.run(
        ["g++", "-O3", "-std=c++17", prog, "-o", "_cand_bin"],
        capture_output=True, text=True, encoding="utf-8", errors="replace"
    )
    if comp.returncode != 0:
        results = {str(t["i"]): None for t in tests}
        print("FORGECORE_RESULTS:" + json.dumps(results))
        sys.exit(0)
    run_cmd = ["./_cand_bin"]
elif prog.endswith(".js") or prog.endswith(".mjs"):
    node_bin = shutil.which("node")
    if not node_bin:
        print("FORGECORE_MISSING_RUNTIME:node")
        sys.exit(2)
    run_cmd = [node_bin, prog]
elif prog.endswith(".go"):
    go_bin = shutil.which("go")
    if not go_bin:
        print("FORGECORE_MISSING_RUNTIME:go")
        sys.exit(2)
    comp = subprocess.run([go_bin, "build", "-o", "_cand_go_bin", prog], capture_output=True, text=True, encoding="utf-8", errors="replace")
    if comp.returncode != 0:
        results = {str(t["i"]): None for t in tests}
        print("FORGECORE_RESULTS:" + json.dumps(results))
        sys.exit(0)
    run_cmd = ["./_cand_go_bin"]
elif prog.endswith(".java"):
    javac_bin = shutil.which("javac")
    java_bin = shutil.which("java")
    if not javac_bin or not java_bin:
        print("FORGECORE_MISSING_RUNTIME:java")
        sys.exit(2)
    comp = subprocess.run([javac_bin, prog], capture_output=True, text=True, encoding="utf-8", errors="replace")
    if comp.returncode != 0:
        results = {str(t["i"]): None for t in tests}
        print("FORGECORE_RESULTS:" + json.dumps(results))
        sys.exit(0)
    cls_name = os.path.splitext(os.path.basename(prog))[0]
    run_cmd = [java_bin, cls_name]
else:
    run_cmd = ["python3", prog]

results = {}
consec_timeouts = 0
for t in tests:
    i = t["i"]
    if consec_timeouts >= 3:
        results[str(i)] = None
        continue
    try:
        with open(f"in_{i}.txt", "r") as fin:
            proc = subprocess.run(
                run_cmd, stdin=fin,
                capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=t["timeout_s"],
            )
        results[str(i)] = proc.stdout if proc.returncode == 0 else None
        consec_timeouts = 0
    except subprocess.TimeoutExpired:
        consec_timeouts += 1
        results[str(i)] = None
    except Exception:
        results[str(i)] = None  # crash dentro do jail -> corretude falha
print("FORGECORE_RESULTS:" + json.dumps(results))
'''


def _stage_batch_dir(candidates_dir: Path, runs: List[Dict]) -> Path:
    """Prepara o diretório que será ingerido no /dev/shm: candidatos + entradas + driver.

    `runs`: [{"i": 0, "prog": "candidate.py", "stdin": "...", "timeout_s": 10}, ...]
    """
    batch = candidates_dir.parent / (candidates_dir.name + "_batch")
    batch.mkdir(parents=True, exist_ok=True)
    # limpa execuções anteriores do lote
    for f in batch.iterdir():
        try:
            f.unlink()
        except OSError:
            pass
    for f in candidates_dir.iterdir():
        (batch / f.name).write_bytes(f.read_bytes())
    idx = [{"i": r["i"], "prog": r["prog"], "timeout_s": r["timeout_s"]} for r in runs]
    (batch / "_tests_index.json").write_text(json.dumps(idx), encoding="utf-8")
    (batch / "_forgecore_driver.py").write_text(_DRIVER_PY, encoding="utf-8")
    for r in runs:
        (batch / f"in_{r['i']}.txt").write_text(r["stdin"], encoding="utf-8")
    return batch


def _collect_batch(batch: Path, runs: List[Dict]) -> List[Dict]:
    out = []
    for r in runs:
        i = r["i"]
        outp = batch / f"out_{i}.txt"
        rcp = batch / f"rc_{i}.txt"
        out.append({
            "stdout": outp.read_text(encoding="utf-8", errors="replace") if outp.exists() else "",
            "returncode": int(rcp.read_text().strip()) if rcp.exists() else -1,
            "status": "ok" if outp.exists() and rcp.exists() and rcp.read_text().strip() == "0" else "crash",
        })
    return out


def _collect_batch_unused():  # removido: saídas voltam pelo stdout, não por arquivo
    return None


def run_batch_isolated(candidates_dir: Path, runs: List[Dict],
                       timeout_total: int = 300) -> Dict:
    """Executa um LOTE inteiro num único boot do jail (T1) ou cru (T3).

    Um boot por teste seria 80x o custo de ingest (~1,5s cada) — o lote paga
    o boot uma vez. As saídas voltam pelo stdout (o /dev/shm evapora, então
    arquivo não é canal). Em falha do T1, degrada para T3 SEM exceção e declara
    no campo isolation.
    """
    if ISO_BWRAP in detect_ladder():
        eng = _titan_engine()
        batch = _stage_batch_dir(candidates_dir, runs)
        audit = "python3 /workspace/_forgecore_driver.py"
        try:
            res = eng.clone_and_audit_in_ram_jail(
                str(batch), audit_command=audit,
                unshare_network=True, cleanup_ram=True, timeout=timeout_total,
            )
            results = _parse_driver_stdout(res.get("stdout", ""), runs)
            if res.get("ok") and results is not None:
                return {"isolation": ISO_BWRAP, "results": results,
                        "jail_proof": res.get("isolation_proof", {})}
        except Exception:
            pass
    # T3: fallback cru, declarado
    return {"isolation": ISO_RAW, "results": _run_batch_raw(candidates_dir, runs)}


def _parse_driver_stdout(driver_stdout: str, runs: List[Dict]) -> Optional[List[Dict]]:
    """O driver imprime um JSON único com todas as saídas do lote."""
    marker = "FORGECORE_RESULTS:"
    for line in driver_stdout.splitlines():
        if line.startswith(marker):
            try:
                data = json.loads(line[len(marker):])
                return [{"stdout": data[str(r["i"])], "returncode": 0, "status": "ok"}
                        for r in runs]
            except (ValueError, KeyError):
                return None
    return None


def _run_batch_raw(candidates_dir: Path, runs: List[Dict]) -> List[Dict]:
    results = []
    if not runs:
        return results
    prog_name = runs[0]["prog"]
    prog = candidates_dir / prog_name
    if prog_name.endswith(".cpp") or prog_name.endswith(".cc") or prog_name.endswith(".c"):
        try:
            from benchmarks.effibenchx import DEFAULT_CPP, CPP_SHIM_DIR
        except ImportError:
            from effibenchx import DEFAULT_CPP, CPP_SHIM_DIR
        bin_out = candidates_dir / "candidate_raw.exe"
        src_txt = prog.read_text(encoding="utf-8", errors="ignore")
        argv = [DEFAULT_CPP, "-O3", "-std=c++17", "-isystem", str(CPP_SHIM_DIR)]
        if os.name == "nt":
            if "getchar_unlocked" in src_txt:
                argv.append("-Dgetchar_unlocked=_getchar_nolock")
            if "putchar_unlocked" in src_txt:
                argv.append("-Dputchar_unlocked=_putchar_nolock")
        argv += [str(prog), "-o", str(bin_out)]
        comp = subprocess.run(argv, capture_output=True, text=True, encoding="utf-8", errors="replace")
        if comp.returncode != 0:
            return [{"stdout": "", "returncode": comp.returncode, "status": "crash"} for _ in runs]
        cmd = [str(bin_out)]
    elif prog_name.endswith(".js") or prog_name.endswith(".mjs"):
        cmd = ["node", str(prog)]
    elif prog_name.endswith(".go"):
        cmd = ["go", "run", str(prog)]
    else:
        entry_py = candidates_dir / "_contained_raw_entry.py"
        try:
            from runtime_containment import build_containment_preamble
            preamble = build_containment_preamble(candidates_dir)
            entry_src = (
                preamble
                + "\nimport runpy as _runpy\n"
                + f"_runpy.run_path({repr(str(prog))}, run_name='__main__')\n"
            )
            entry_py.write_text(entry_src, encoding="utf-8")
            cmd = [sys.executable, str(entry_py)]
        except Exception:
            cmd = [sys.executable, str(prog)]
    for r in runs:
        try:
            proc = subprocess.run(
                cmd, input=r["stdin"],
                capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=r["timeout_s"],
            )
            results.append({"stdout": proc.stdout,
                            "returncode": proc.returncode,
                            "status": "ok" if proc.returncode == 0 else "crash"})
        except subprocess.TimeoutExpired:
            results.append({"stdout": "", "returncode": -1, "status": "timeout"})
        except OSError:
            results.append({"stdout": "", "returncode": -1, "status": "crash"})
    return results


# ---------------------------------------------------------------- veredito
def isolation_tag() -> str:
    """O nível que será usado de fato (primeiro da escada)."""
    lad = detect_ladder()
    return lad[0] if lad else ISO_RAW
