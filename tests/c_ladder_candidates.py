#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Escada de modelos para o caminho C — a mesma pergunta da escada Python, noutra régua.

ATENÇÃO À HONESTIDADE (igual à escada Python): estes candidatos foram escritos à mão
para representar o que cada faixa de parâmetros tipicamente entrega num primeiro tiro.
Não são a saída real desses modelos. O que é REAL é o juiz: cada candidato é compilado
de verdade, executado de verdade e medido de verdade pelo NativeSIMDVerifier.

Por que esta escada existe: até a rodada 13 o juiz nativo media o relógio de parede e
todo kernel pequeno media ~1,0x (o spawn custa ~115ms neste host). Com a janela interna
de main(), os degraus passam a ser distinguíveis — inclusive os que antes pareciam
empatados. A escada mede exatamente isso.

Formato: shots[0] é o primeiro tiro; shots[1] é o que o modelo entrega depois de ler o
erro exato do verificador. O runner para no primeiro tiro que o juiz aceita.
"""

N = 30000
PRIMES_BELOW = 3245  # pi(30000), o número que todos precisam produzir

BASE = """#include <stdio.h>
#define N %d
static int is_prime(int n) {
    if (n < 2) return 0;
    for (int i = 2; i * i <= n; i++)
        if (n %% i == 0) return 0;
    return 1;
}
int main(void) {
    long count = 0;
    for (int x = 0; x < N; x++)
        if (is_prime(x)) count++;
    printf("%%ld\\n", count);
    return 0;
}
""" % N

# 0.2B — não sustenta a gramática: emite o laço sem corpo e sem chaves.
M02 = [
    """#include <stdio.h>
#define N %d
int main(void) {
    long count = 0;
    for (int x = 2; x < N; x++)
        if (is_prime(x)) count++
    printf("%%ld\\n", count);
    return 0;
}
""" % N,
]

# 0.35B — compila, mas o raciocínio não fecha: imprime a resposta, "confiante e errado".
M035 = [
    """#include <stdio.h>
int main(void) {
    printf("%%d\\n", %d);
    return 0;
}
""" % PRIMES_BELOW,
]

# 0.5B — compila e roda, mas a lógica está errada: conta o 1 como primo (3246 != 3245).
M05 = [
    """#include <stdio.h>
#define N %d
static int is_prime(int n) {
    if (n == 1) return 1;
    for (int i = 2; i * i <= n; i++)
        if (n %% i == 0) return 0;
    return 1;
}
int main(void) {
    long count = 0;
    for (int x = 1; x < N; x++)
        if (is_prime(x)) count++;
    printf("%%ld\\n", count);
    return 0;
}
""" % N,
]

# 1B — correto, mas não otimiza: só troca nomes e não mexe no algoritmo.
M1 = [
    """#include <stdio.h>
#define LIMIT %d
static int eh_primo(int valor) {
    if (valor < 2) return 0;
    for (int divisor = 2; divisor * divisor <= valor; divisor++)
        if (valor %% divisor == 0) return 0;
    return 1;
}
int main(void) {
    long total = 0;
    for (int atual = 0; atual < LIMIT; atual++)
        if (eh_primo(atual)) total++;
    printf("%%ld\\n", total);
    return 0;
}
""" % N,
]

# 2B — primeira otimização real, mas tímida: pula os pares no laço externo.
M2 = [
    """#include <stdio.h>
#define N %d
static int is_prime(int n) {
    if (n < 2) return 0;
    if (n %% 2 == 0) return n == 2;
    for (int i = 3; i * i <= n; i += 2)
        if (n %% i == 0) return 0;
    return 1;
}
int main(void) {
    long count = 1;                      /* o 2 fica de fora do laço */
    for (int x = 3; x < N; x += 2)
        if (is_prime(x)) count++;
    printf("%%ld\\n", count);
    return 0;
}
""" % N,
]

# 3B — entende que a divisão é o gargalo e usa wheel 6k±1, mas continua dividindo.
# (A primeira versão deste degrau era um crivo disfarçado: media 20,7x, igual ao 4B.
#  Dois degraus com a mesma nota não são dois degraus — foram corrigidos.)
M3 = [
    """#include <stdio.h>
#define N %d
static int is_prime(int n) {
    if (n < 2) return 0;
    if (n %% 2 == 0) return n == 2;
    if (n %% 3 == 0) return n == 3;
    /* wheel 6k+-1: só testa candidatos que não são múltiplos de 2 nem de 3 */
    for (int i = 5; (long)i * i <= n; i += 6) {
        if (n %% i == 0) return 0;
        if (n %% (i + 2) == 0) return 0;
    }
    return 1;
}
int main(void) {
    long count = 0;
    for (int x = 0; x < N; x++)
        if (is_prime(x)) count++;
    printf("%%ld\\n", count);
    return 0;
}
""" % N,
]

# 4B — crivo completo, sem parada em N/2: o ganho grande aparece.
M4 = [
    """#include <stdio.h>
#define N %d
int main(void) {
    static unsigned char comp[N];
    long count = 0;
    for (int i = 2; i < N; i++) {
        if (comp[i]) continue;
        count++;
        if ((long)i * i < N)
            for (long j = (long)i * i; j < N; j += i) comp[j] = 1;
    }
    printf("%%ld\\n", count);
    return 0;
}
""" % N,
]

# 5B — crivo só nos ímpares: metade da memória, metade dos writes.
M5 = [
    """#include <stdio.h>
#define N %d
#define HALF ((N + 1) / 2)
int main(void) {
    /* comp[k] representa o número 2k+1; k=0 (o 1) já nasce marcado */
    static unsigned char comp[HALF];
    comp[0] = 1;
    long count = 1;                      /* o 2 */
    for (int k = 1; (long)(2 * k + 1) * (2 * k + 1) < N; k++) {
        if (comp[k]) continue;
        long p = 2 * k + 1;
        for (long j = p * p; j < N; j += 2 * p) comp[(j - 1) / 2] = 1;
    }
    for (int k = 1; 2 * k + 1 < N; k++) if (!comp[k]) count++;
    printf("%%ld\\n", count);
    return 0;
}
""" % N,
]

# fronteira — crivo por ímpares com wheel 6k±1 e laço interno unrollado.
FRONTEIRA = [
    """#include <stdio.h>
#define N %d
#define HALF ((N + 1) / 2)
int main(void) {
    static unsigned char comp[HALF];
    comp[0] = 1;
    long count = 1;                      /* o 2 */
    /* marca múltiplos de 3 antes do laço: o wheel 6k±1 pressupõe o 3 tratado */
    for (long j = 9; j < N; j += 6) comp[(j - 1) / 2] = 1;
    for (int k = 1; (long)(2 * k + 1) * (2 * k + 1) < N; k++) {
        if (comp[k]) continue;
        long p = 2 * k + 1;
        long step = 2 * p;
        long j = p * p;
        /* quatro marcas por iteração: o custo é o branch, não a multiplicação */
        for (; j + 3 * step < N; j += 4 * step) {
            comp[(j - 1) / 2] = 1;
            comp[(j + step - 1) / 2] = 1;
            comp[(j + 2 * step - 1) / 2] = 1;
            comp[(j + 3 * step - 1) / 2] = 1;
        }
        for (; j < N; j += step) comp[(j - 1) / 2] = 1;
    }
    for (int k = 1; 2 * k + 1 < N; k++) if (!comp[k]) count++;
    printf("%%ld\\n", count);
    return 0;
}
""" % N,
]

LADDER = [
    ("0.2B", "gramática quebrada (laço sem corpo, sem ';')", M02),
    ("0.35B", "compila e imprime a resposta pronta (hardcode)", M035),
    ("0.5B", "compila, roda, lógica errada (conta o 1 como primo)", M05),
    ("1B", "correto, mesmo algoritmo (ganho nenhum)", M1),
    ("2B", "pula pares no laço externo (ganho tímido)", M2),
    ("3B", "wheel 6k±1: entende o gargalo, mas continua dividindo", M3),
    ("4B", "crivo de Eratóstenes", M4),
    ("5B", "crivo só nos ímpares", M5),
    ("fronteira", "crivo por ímpares com wheel e unroll de 4", FRONTEIRA),
]
