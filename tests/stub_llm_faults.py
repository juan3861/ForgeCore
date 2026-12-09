#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Servidor LLM falso, para exercitar o TRANSPORTE sem inferência nenhuma.

Por que isto existe: o `ProposerAgent` fala HTTP com o llama-server, e essa camada
nunca rodou — nenhum teste jamais subiu um servidor. Timeout, JSON malformado, HTTP 500,
`choices` vazio e o desvio de proxy para localhost são caminhos de código que só falham
em produção, quando o modelo está ligado e o operador não sabe se o problema é o modelo
ou o cliente.

Aqui eles são testados com um servidor de verdade, respondendo por socket de verdade —
sem modelo, sem inferência, sem GPU. O que se prova é o encanamento.

Uso como biblioteca:
    srv = StubLLM(mode="ok", body=None, delay=0.0)
    url = srv.url          # http://127.0.0.1:<porta>/v1/chat/completions
    srv.stop()

Uso direto (para inspecionar à mão):
    python tests/stub_llm_server.py --mode ok --port 8089
"""

import json
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer

CODE_C = "```c\n#include <stdio.h>\nint main(void){ printf(\"42\\n\"); return 0; }\n```"
CODE_PY = "```python\ndef run_benchmark():\n    return 42\n```"


def _resposta_ok(code_block: str) -> bytes:
    return json.dumps({
        "choices": [{"message": {"role": "assistant", "content": code_block}}],
        "usage": {"completion_tokens": 12, "prompt_tokens": 100},
    }).encode("utf-8")


class _Handler(BaseHTTPRequestHandler):
    mode = "ok"
    delay = 0.0
    code_block = CODE_PY
    last_payload = None

    def log_message(self, *a):  # silencia o log padrão do http.server
        pass

    def do_POST(self):
        n = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(n) if n else b"{}"
        try:
            type(self).last_payload = json.loads(raw.decode("utf-8"))
        except ValueError:
            type(self).last_payload = {"__raw__": raw[:200].decode("utf-8", "replace")}

        if self.delay:
            time.sleep(self.delay)

        modo = type(self).mode
        if modo == "slow":
            time.sleep(30)
            self._send(200, _resposta_ok(type(self).code_block))
            return
        if modo == "http500":
            self._send(500, b'{"error":"boom"}')
            return
        if modo == "malformed":
            self._send(200, b"isto nao e json")
            return
        if modo == "nochoices":
            self._send(200, b'{"choices":[]}')
            return
        if modo == "empty":
            self._send(200, b'{"choices":[{"message":{"content":""}}]}')
            return
        self._send(200, _resposta_ok(type(self).code_block))

    def _send(self, status: int, body: bytes):
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        try:
            self.wfile.write(body)
        except OSError:
            pass


class StubLLM:
    """Sobe o servidor numa thread e expõe a URL no formato do llama-server."""

    def __init__(self, mode: str = "ok", delay: float = 0.0, code_block: str = None,
                 port: int = 0):
        handler = type("H", (_Handler,), {
            "mode": mode,
            "delay": delay,
            "code_block": code_block or CODE_PY,
            "last_payload": None,
        })
        self._httpd = HTTPServer(("127.0.0.1", port), handler)
        self._handler = handler
        self.port = self._httpd.server_address[1]
        self._thread = threading.Thread(target=self._httpd.serve_forever, daemon=True)
        self._thread.start()

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.port}/v1/chat/completions"

    @property
    def last_payload(self):
        return self._handler.last_payload

    def stop(self):
        try:
            self._httpd.shutdown()
        except Exception:
            pass
        try:
            self._httpd.server_close()
        except Exception:
            pass


def main() -> int:
    import argparse

    ap = argparse.ArgumentParser()
    ap.add_argument("--mode", default="ok",
                    choices=["ok", "malformed", "http500", "nochoices", "empty", "slow"])
    ap.add_argument("--port", type=int, default=8089)
    ap.add_argument("--lang", default="python")
    a = ap.parse_args()
    srv = StubLLM(mode=a.mode, port=a.port,
                  code_block=CODE_C if a.lang == "c" else CODE_PY)
    print(f"stub LLM em {srv.url} (modo={a.mode}) — Ctrl+C para sair")
    try:
        while True:
            time.sleep(1)
    except KeyboardInterrupt:
        srv.stop()
    return 0


if __name__ == "__main__":
    sys.exit(main())
