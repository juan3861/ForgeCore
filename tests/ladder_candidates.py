#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Escada de modelos simulada.

ATENÇÃO À HONESTIDADE: estes candidatos foram escritos à mão para representar o que
cada faixa de parâmetros tipicamente produz num primeiro tiro — não são a saída real
desses modelos. O que é real é o JUIZ: cada candidato passa pelo verificador
determinístico de verdade, compila/executa de verdade e é medido de verdade.

A escada existe para responder uma pergunta só: quando o proponente piora, o sistema
piora junto ou o juiz segura? E o feedback do juiz consegue resgatar o degrau?

shots = respostas em sequência. shots[0] é o primeiro tiro; shots[1] é o que o modelo
produz depois de ler o erro exato devolvido pelo verificador.
"""

N = 30000

BASE = """def run_benchmark():
    n = %d
    count = 0
    for x in range(2, n):
        is_prime = True
        for d in range(2, int(x ** 0.5) + 1):
            if x %% d == 0:
                is_prime = False
                break
        if is_prime:
            count += 1
    return count
""" % N

# 0.2B — não sustenta a gramática: o modelo emite um fragmento com erro de sintaxe.
M02 = [
    """def run_benchmark():
    n = %d
    count = 0
    for x in range(2, n)
        if is_prime(x):
            count += 1
    return count
""" % N,
]

# 0.35B — gramática ok, mas o raciocínio não fecha: devolve constante, "confiante e errado".
M035 = [
    """def run_benchmark():
    return 0
""",
]

# 0.5B — não sustenta a gramática. Erra a sintaxe e não corrige nem com o erro na mão.
M05 = [
    """def run_benchmark():
    n = %d
    count = 0
    for x in range(2, n)
        if is_prime(x):
            count += 1
    return count
""" % N,
    """def run_benchmark():
    n = %d
    count = 0
    for x in range(2, n):
    is_prime = True
    return count
""" % N,
]

# 1B — sintaxe ok, mas não produz transformação. Reescreve igual, depois só comenta.
M1 = [
    BASE,
    BASE.replace("def run_benchmark():", "def run_benchmark():\n    # otimizado"),
    BASE.replace("count = 0", "count = 0  # contador"),
]

# 2B — otimiza e quebra a semântica. Depois de ler a divergência, corrige a semântica
#      mas não otimiza. Só na terceira tentativa chega no ganho real.
M2 = [
    """def run_benchmark():
    n = %d
    count = 0
    for x in range(3, n):
        is_prime = True
        for d in range(2, int(x ** 0.5) + 1):
            if x %% d == 0:
                is_prime = False
                break
        if is_prime:
            count += 1
    return count
""" % N,
    BASE,
    """def run_benchmark():
    n = %d
    count = 1
    for x in range(3, n, 2):
        is_prime = True
        for d in range(2, int(x ** 0.5) + 1):
            if x %% d == 0:
                is_prime = False
                break
        if is_prime:
            count += 1
    return count
""" % N,
]

# 3B — uma otimização correta: pula os pares no laço externo.
M3 = [
    """def run_benchmark():
    n = %d
    count = 1
    for x in range(3, n, 2):
        is_prime = True
        for d in range(2, int(x ** 0.5) + 1):
            if x %% d == 0:
                is_prime = False
                break
        if is_prime:
            count += 1
    return count
""" % N,
]

# 4B — compõe duas: pula pares fora e dentro.
M4 = [
    """def run_benchmark():
    n = %d
    count = 1
    for x in range(3, n, 2):
        is_prime = True
        for d in range(3, int(x ** 0.5) + 1, 2):
            if x %% d == 0:
                is_prime = False
                break
        if is_prime:
            count += 1
    return count
""" % N,
]

# 5B — estratégia diferente, mesmo patamar: divide só pelos primos já encontrados.
#      Medido: fica no mesmo platô do 4B (~1.8x). Escala maior não compra algoritmo novo.
M5 = [
    """def run_benchmark():
    n = %d
    primes = []
    for x in range(2, n):
        is_prime = True
        for q in primes:
            if q * q > x:
                break
            if x %% q == 0:
                is_prime = False
                break
        if is_prime:
            primes.append(x)
    return len(primes)
""" % N,
]

# Fronteira — não otimiza o laço, troca o algoritmo: crivo de Eratóstenes.
FRONTIER = [
    """def run_benchmark():
    n = %d
    sieve = bytearray(b"\\x01") * n
    sieve[0:2] = b"\\x00\\x00"
    i = 2
    while i * i < n:
        if sieve[i]:
            sieve[i * i::i] = bytearray(len(range(i * i, n, i)))
        i += 1
    return sum(sieve)
""" % N,
]

LADDER = [
    ("0.2B", M02, "não sustenta a gramática — fragmento com erro de sintaxe"),
    ("0.35B", M035, "gramática ok, raciocínio vazio — devolve constante"),
    ("0.5B", M05, "sintaxe inválida — nem com o erro na mão ele corrige"),
    ("1B", M1, "sintaxe ok, zero transformação — reescreve igual"),
    ("2B", M2, "otimiza e quebra a semântica; corrige com a divergência exata"),
    ("3B", M3, "uma otimização correta (laço externo)"),
    ("4B", M4, "compõe duas (externo + interno)"),
    ("5B", M5, "estratégia nova (divide só por primos) — mesmo platô"),
    ("fronteira", FRONTIER, "troca o algoritmo (crivo)"),
]
