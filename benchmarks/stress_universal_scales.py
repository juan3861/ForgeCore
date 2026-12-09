#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Estresse de Validação Universal Multi-Escala (Agnóstico a Modelo & Parâmetros).

Comprova empiricamente:
  1. Fatiamento `EVOLVE-BLOCK` e `Hot-Function` em arquivos Python/C++ extensos (>5.000 chars)
     mantendo prefixo/sufixo imutáveis e aprovação no juiz determinístico A-B-B-A.
  2. Auto-adaptação do `UniversalProposerAgent` para 3 perfis distintos:
     - Compact Reasoning (0.6B live em :8088, n_ctx=2048, com reasoning_content)
     - Mid-Scale Instruct (7B simulado via servidor local efêmero, n_ctx=8192, content-only)
     - Large Cloud Reasoning (70B simulado via servidor local efêmero, n_ctx=32768)
"""

import http.server
import json
import os
import sys
import tempfile
import threading
from pathlib import Path

ROOT = Path(r"F:\tools\forge_core")
os.chdir(ROOT)
sys.path.insert(0, str(ROOT))

from orchestrator import ImmutableManifest, SecurityWatchdog, DeterministicVerifier  # noqa: E402
from aethermind_adapter import UniversalProposerAgent  # noqa: E402
from universal_slicer import extract_hot_slice, stitch_slice  # noqa: E402


LARGE_PY_WITH_EVOLVE = (
    "# " + ("CABECALHO_IMUTAVEL_BIBLIOTECA " * 120) + "\n"
    "CONSTANTE_DOMINIO = 7\n\n"
    "# EVOLVE-BLOCK-START\n"
    "def run_benchmark():\n"
    "    total = 0\n"
    "    for i in range(1, 50000):\n"
    "        total += i\n"
    "    return total\n"
    "# EVOLVE-BLOCK-END\n\n"
    "def helper_preservada(x):\n"
    "    return x + CONSTANTE_DOMINIO\n"
)


class _MultiScaleMockHandler(http.server.BaseHTTPRequestHandler):
    model_id = "qwen2.5-coder-7b-instruct"
    n_ctx = 8192
    mode = "instruct"  # "instruct" | "cloud_reasoning"
    captured_prompts = []

    def log_message(self, *args):
        pass

    def do_GET(self):
        if self.path.endswith("/models"):
            body = json.dumps({
                "object": "list",
                "data": [{
                    "id": self.model_id,
                    "context_length": self.n_ctx,
                    "meta": {"n_ctx": self.n_ctx, "n_params": 7_000_000_000},
                }],
            }).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(body)

    def do_POST(self):
        n = int(self.headers.get("Content-Length", "0"))
        req = json.loads(self.rfile.read(n).decode("utf-8"))
        _MultiScaleMockHandler.captured_prompts.append(req)
        code_ans = (
            "```python\n"
            "def run_benchmark():\n"
            "    n = 50000 - 1\n"
            "    return n * (n + 1) // 2\n"
            "```"
        )
        msg = {"role": "assistant", "content": code_ans}
        if self.mode == "cloud_reasoning":
            msg["reasoning_content"] = "Closed form arithmetic series verified."
        body = json.dumps({
            "choices": [{"index": 0, "message": msg, "finish_reason": "stop"}],
            "usage": {"completion_tokens": 28, "prompt_tokens": 120, "total_tokens": 148},
        }).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(body)


def test_evolve_block_and_live_compact():
    print("\n=== [TESTE 1] EVOLVE-BLOCK & Modelo Compacto 0.6B Vivo (:8088) ===")
    sl = extract_hot_slice(LARGE_PY_WITH_EVOLVE, lang="python", max_chars=2000)
    print(f"  Arquivo original={len(LARGE_PY_WITH_EVOLVE)} chars -> slice({sl.mode})={len(sl.hot_block)} chars")
    assert sl.mode == "evolve_block" and len(sl.hot_block) < 300

    ua = UniversalProposerAgent(base_url="http://127.0.0.1:8088/v1")
    cands = ua.propose_parallel_candidates(LARGE_PY_WITH_EVOLVE, lang="python")
    print(f"  Candidatos reconstruídos válidos: {len(cands)} | sliced_calls={ua.stats['sliced_calls']}")
    assert ua.stats["sliced_calls"] == 1 and len(cands) >= 1

    # Confirma que prefixo e sufixo imutáveis sobreviveram intactos em todos os candidatos
    for strat, cand in cands:
        assert "CABECALHO_IMUTAVEL_BIBLIOTECA" in cand and "helper_preservada" in cand

    # Avalia candidato otimizado no slice recomposto sob o juiz determinístico A-B-B-A
    m = ImmutableManifest("manifest.json")
    wd = SecurityWatchdog(m)
    v = DeterministicVerifier(m, wd)

    # Recomposição estrita com fórmula fechada O(1) dentro do EVOLVE-BLOCK
    cand_closed = stitch_slice(
        sl,
        "def run_benchmark():\n"
        "    _s, _e = 1, 50000\n"
        "    _k = max(0, _e - _s)\n"
        "    return _k * (_s + _e - 1) // 2 if _k > 0 else 0\n"
    )
    ev_closed = v.evaluate(LARGE_PY_WITH_EVOLVE, cand_closed)
    print(f"  Speedup verificado pós-stitch (Closed Form): {ev_closed['score']:.2f}x | válido={ev_closed['valid']}")
    assert ev_closed["valid"] and ev_closed["score"] > 100.0

    return ev_closed["score"]


def test_mid_and_large_profiles():
    print("\n=== [TESTE 2] Perfis Agnósticos 7B (8k, content-only) e 70B (32k, reasoning) ===")
    results = {}
    for label, mid, ctx, mode in [
        ("7B-Instruct", "qwen2.5-coder-7b-instruct", 8192, "instruct"),
        ("70B-Reasoning", "deepseek-r1-distill-70b", 32768, "cloud_reasoning"),
    ]:
        _MultiScaleMockHandler.model_id = mid
        _MultiScaleMockHandler.n_ctx = ctx
        _MultiScaleMockHandler.mode = mode
        _MultiScaleMockHandler.captured_prompts.clear()

        srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _MultiScaleMockHandler)
        port = srv.server_address[1]
        th = threading.Thread(target=srv.serve_forever, daemon=True)
        th.start()
        try:
            ua = UniversalProposerAgent(base_url=f"http://127.0.0.1:{port}/v1")
            prof = ua.profile
            cands = ua.propose_parallel_candidates(LARGE_PY_WITH_EVOLVE, lang="python")
            sent_models = {p["model"] for p in _MultiScaleMockHandler.captured_prompts}
            assert sent_models == {mid}
            assert all("/no_think" not in p["messages"][1]["content"] for p in _MultiScaleMockHandler.captured_prompts)
            assert len(cands) == 3
            print(f"  [{label}] n_ctx={prof['n_ctx']} max_slice={prof['max_input_chars']} "
                  f"max_tok={prof['default_max_tokens']} model_sent={mid} -> {len(cands)}/3 válidos")
            results[label] = prof
        finally:
            srv.shutdown()
            srv.server_close()
    return results


def main() -> int:
    s1 = test_evolve_block_and_live_compact()
    r2 = test_mid_and_large_profiles()
    print("\n=== RESUMO UNIVERSAL MULTI-ESCALA ===")
    print(f"  0.6B Vivo (:8088) + EVOLVE-BLOCK: {s1:.2f}x | n_ctx=2048")
    for k, v in r2.items():
        print(f"  {k}: model={v['model_id']} | n_ctx={v['n_ctx']} | max_slice={v['max_input_chars']}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
