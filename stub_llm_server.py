#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Stub determinístico do llama-server (API OpenAI-compatible).

IMPORTANTE: isto NÃO é um modelo de linguagem. É um fixture de teste que devolve
respostas fixas para que o loop Proponente-Verificador possa ser exercitado de ponta
a ponta numa máquina sem nenhum .gguf instalado. A interface é idêntica à do
llama-server real: trocar `llm_endpoint.url` no manifest e matar este processo é
suficiente para usar inferência de verdade.
"""

import json
import re
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

PROPOSALS = {
    "A": "def run_benchmark():\n    return sum(range(2, 300001, 2))\n",
    "B": "def run_benchmark():\n    n = 150000\n    return n * (n + 1)\n",
    "C": "def run_benchmark():\n    return sum(x for x in range(1, 300001) if x % 2 == 0)\n",
}

SKILL = '''import re

PATTERN = re.compile(
    r"total\\s*=\\s*0\\s*\\n\\s*for\\s+(\\w+)\\s+in\\s+range\\(1,\\s*(\\d+)\\):\\s*\\n\\s*if\\s+\\1\\s*%\\s*2\\s*==\\s*0:\\s*\\n\\s*total\\s*\\+=\\s*\\1"
)


def match(code: str) -> bool:
    return bool(PATTERN.search(code))


def apply(code: str) -> str:
    def replacer(m):
        upper = int(m.group(2))
        return f"total = sum(range(2, {upper}, 2))"

    return PATTERN.sub(replacer, code)
'''


C_SKILL = r'''import re

TARGET_LANG = "c"
DESCRIPTION = "Reassocia reducao float em 4 acumuladores independentes para destravar SIMD."

PATTERN = re.compile(
    r"float\s+(\w+)\s*=\s*0\.0f;\s*\n\s*for\s*\(\s*int\s+(\w+)\s*=\s*0\s*;\s*\2\s*<\s*(\w+)\s*;\s*\2\+\+\s*\)\s*\n?\s*\1\s*\+=\s*(\w+)\[\2\]\s*\*\s*(\w+)\[\2\]\s*;\s*\n\s*return\s+\1\s*;"
)


def match(code: str) -> bool:
    return bool(PATTERN.search(code))


def apply(code: str) -> str:
    def repl(m):
        acc, i, n, a, b = m.groups()
        return (
            f"float {acc}0 = 0.f, {acc}1 = 0.f, {acc}2 = 0.f, {acc}3 = 0.f;\n"
            f"    int {i} = 0;\n"
            f"    for (; {i} + 4 <= {n}; {i} += 4) {{\n"
            f"        {acc}0 += {a}[{i}] * {b}[{i}]; {acc}1 += {a}[{i}+1] * {b}[{i}+1];\n"
            f"        {acc}2 += {a}[{i}+2] * {b}[{i}+2]; {acc}3 += {a}[{i}+3] * {b}[{i}+3];\n"
            f"    }}\n"
            f"    for (; {i} < {n}; {i}++) {acc}0 += {a}[{i}] * {b}[{i}];\n"
            f"    return ({acc}0 + {acc}1) + ({acc}2 + {acc}3);"
        )

    return PATTERN.sub(repl, code)
'''


def pick_strategy(user_prompt: str) -> str:
    if "Estratégia B" in user_prompt:
        return "B"
    if "Estratégia C" in user_prompt:
        return "C"
    return "A"


def add_restrict(src: str) -> str:
    for ptr in ("float *a", "float *b", "float *out"):
        src = src.replace(ptr, ptr.replace("*", "* __restrict "))
    return src


def reduce_candidate(src: str, strategy: str) -> str:
    """Reassociação manual: 4 acumuladores independentes destravam o SIMD numa
    redução float, onde o compilador preserva a ordem por semântica de FP."""
    old = "    float acc = 0.0f;\n    for (int i = 0; i < n; i++) acc += a[i] * b[i];\n    return acc;"
    if strategy == "C" or old not in src:
        return src
    new = (
        "    float s0 = 0.f, s1 = 0.f, s2 = 0.f, s3 = 0.f;\n"
        "    int i = 0;\n"
        "    for (; i + 4 <= n; i += 4) {\n"
        "        s0 += a[i] * b[i]; s1 += a[i+1] * b[i+1];\n"
        "        s2 += a[i+2] * b[i+2]; s3 += a[i+3] * b[i+3];\n"
        "    }\n"
        "    for (; i < n; i++) s0 += a[i] * b[i];\n"
        "    return (s0 + s1) + (s2 + s3);"
    )
    return src.replace(old, new)


def c_candidate(user_prompt: str, strategy: str) -> str:
    match = re.search(r"```[a-zA-Z]*[ \t]*\r?\n?(.*?)```", user_prompt, re.DOTALL)
    src = match.group(1).strip() if match else ""
    if "reduce_sum" in src:
        return reduce_candidate(src, strategy)
    if strategy == "C":
        return src
    if strategy == "B":
        return src.replace(
            "for (int i = 0; i < n; i++) {",
            "#pragma clang loop vectorize(enable)\n    for (int i = 0; i < n; i++) {",
        ).replace("float *a", "float * __restrict a").replace("float *b", "float * __restrict b").replace(
            "float *out", "float * __restrict out"
        )
    return add_restrict(src)


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_POST(self):
        length = int(self.headers.get("Content-Length", 0))
        body = json.loads(self.rfile.read(length).decode("utf-8"))
        system = body["messages"][0]["content"]
        user = body["messages"][-1]["content"]

        if "Compilador de Heurísticas" in system:
            skill = C_SKILL if "TARGET_LANG" in system else SKILL
            content = "```python\n" + skill + "```"
        elif "#include" in user:
            strategy = pick_strategy(user)
            content = "```c\n" + c_candidate(user, strategy) + "\n```"
        else:
            content = "```python\n" + PROPOSALS[pick_strategy(user)] + "```"

        payload = {
            "id": "stub-1",
            "object": "chat.completion",
            "model": body.get("model", "stub"),
            "choices": [
                {
                    "index": 0,
                    "message": {"role": "assistant", "content": content},
                    "finish_reason": "stop",
                }
            ],
            "usage": {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0},
        }
        raw = json.dumps(payload).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)


if __name__ == "__main__":
    import argparse
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=8080)
    args = ap.parse_args()
    srv = ThreadingHTTPServer(("127.0.0.1", int(args.port)), Handler)
    print(f"stub llama-server em http://127.0.0.1:{args.port} (fixture, nao e modelo)")
    srv.serve_forever()
