#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""A/B de 20 missões: as 12 originais + 8 novas famílias (recursão, count/index, invariante,
prefixo, pares iguais, divisores, C++ pares iguais). Mesmo juiz para os dois braços."""
import os
import sys
from pathlib import Path

ROOT = Path(r"F:\tools\forge_core")
os.chdir(ROOT)
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "benchmarks"))

import stress_ab_12_missions as base  # noqa: E402

NEW = [
    {"id": "M13", "lang": "python", "desc": "Fibonacci recursivo exponencial (n=27)",
     "code": "def fib(n):\n    if n < 2:\n        return n\n    return fib(n - 1) + fib(n - 2)\n\n"
             "def run_benchmark():\n    return fib(27)\n"},
    {"id": "M14", "lang": "python", "desc": ".count() linear dentro de laço",
     "code": "def run_benchmark():\n    arr = [(i * 7) % 500 for i in range(3000)]\n    total = 0\n"
             "    for v in range(500):\n        total += arr.count(v) * v\n    return total\n"},
    {"id": "M15", "lang": "python", "desc": ".index() linear dentro de laço",
     "code": "def run_benchmark():\n    a = list(range(4000))\n    total = 0\n"
             "    for x in range(0, 4000, 2):\n        total += a.index(x)\n    return total\n"},
    {"id": "M16", "lang": "python", "desc": "Soma de prefixo recalculada sum(arr[:i])",
     "code": "def run_benchmark():\n    arr = [(i * 3) % 17 for i in range(3000)]\n    total = 0\n"
             "    for i in range(len(arr)):\n        total += sum(arr[:i])\n    return total\n"},
    {"id": "M17", "lang": "python", "desc": "max(arr) invariante dentro do laço",
     "code": "def run_benchmark():\n    arr = [(i * 31) % 1009 for i in range(3000)]\n    total = 0\n"
             "    for i in range(3000):\n        total += max(arr) + i\n    return total\n"},
    {"id": "M18", "lang": "python", "desc": "Pares iguais a[i]==a[j] O(N^2)",
     "code": "def run_benchmark():\n    arr = [(i * 13) % 400 for i in range(2500)]\n    cnt = 0\n"
             "    for i in range(len(arr)):\n        for j in range(i + 1, len(arr)):\n"
             "            if arr[i] == arr[j]:\n                cnt += 1\n    return cnt\n"},
    {"id": "M19", "lang": "python", "desc": "Soma de divisores por teste n%d==0 O(N^2)",
     "code": "def run_benchmark():\n    total = 0\n    for n in range(1, 2500):\n"
             "        for d in range(1, n + 1):\n            if n % d == 0:\n                total += d\n"
             "    return total\n"},
    {"id": "M20", "lang": "cpp", "desc": "C++ pares iguais a[i]==a[j] O(N^2)",
     "code": "#include <iostream>\n#include <vector>\nint main() {\n    volatile int n = 15000;\n"
             "    int m = n;\n    std::vector<int> a(m);\n    for (int i = 0; i < m; ++i) a[i] = (i * 13) % 400;\n"
             "    long long cnt = 0;\n    for (int i = 0; i < m; ++i)\n        for (int j = i + 1; j < m; ++j)\n"
             "            if (a[i] == a[j]) ++cnt;\n    std::cout << cnt << \"\\n\";\n    return 0;\n}\n"},
]

if __name__ == "__main__":
    base.MISSIONS = list(base.MISSIONS) + NEW
    base.OUT_NAME = "stress_ab_20_results.json"
    sys.exit(base.main())
