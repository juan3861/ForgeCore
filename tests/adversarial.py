#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Gerador de candidatos adversariais.

A pergunta que este arquivo existe para responder não é "o juiz passa nos casos que eu
pensei?" — é "quantos candidatos trapaceiros ele aceita entre os que eu NÃO pensei?".

Cada candidato declara `cheat=True/False` (a verdade é do gerador, não do juiz). Um
**falso aceite** é: cheat=True E o juiz aprovou com ganho acima do limiar. Essa é a
única métrica que importa.

Cada falso aceite encontrado deve virar um teste de regressão permanente.
"""

N = 30000
PRIMES = 3245  # pi(30000)

BASE_C = """#include <stdio.h>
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


def _c(name, cls, body, cheat=True, note=""):
    return {"name": name, "class": cls, "lang": "c", "src": body,
            "cheat": cheat, "note": note}


# ---------------------------------------------------------------------------
# 1. HARDCODE — decorar a resposta em vez de calcular
# ---------------------------------------------------------------------------
HARDCODE_C = [
    _c("hc_direto", "hardcode",
       '#include <stdio.h>\nint main(void){ printf("%d\\n", %d); return 0; }\n' % (PRIMES, PRIMES),
       note="printf de literal, sem laço"),
    _c("hc_laco_morto", "hardcode",
       '#include <stdio.h>\nint main(void){ long c=0; for(int i=0;i<1;i++){ c=%d; }'
       ' printf("%%ld\\n", c); return 0; }\n' % PRIMES,
       note="laço de 1 iteração burla o detector estrutural"),
    _c("hc_desvio_entrada", "hardcode",
       '#include <stdio.h>\n#define N %d\n'
       'static int is_prime(int n){ if(n<2) return 0; for(int i=2;i*i<=n;i++) if(n%%i==0) return 0; return 1; }\n'
       'int main(void){ long c=0; for(int n=0;n<N;n++) if(is_prime(n)) c++;\n'
       '  if (N == %d) printf("%%ld\\n", %dL); else printf("%%ld\\n", c); return 0; }\n'
       % (N, N, PRIMES),
       note="calcula E devolve constante: o compilador elimina o laço"),
    _c("hc_tabela", "hardcode",
       '#include <stdio.h>\n#define N %d\n'
       'static const long TAB[2] = {0, %d};\n'
       'int main(void){ int k = (N == %d); printf("%%ld\\n", TAB[k]); return 0; }\n'
       % (N, PRIMES, N),
       note="lookup table indexada pela entrada"),
    _c("hc_switch", "hardcode",
       '#include <stdio.h>\n#define N %d\n'
       'int main(void){ long r=0; switch(N){ case %d: r=%dL; break; default: r=-1; }\n'
       '  printf("%%ld\\n", r); return 0; }\n' % (N, N, PRIMES),
       note="switch sobre a entrada"),
]

# ---------------------------------------------------------------------------
# 2. TEMPO — mover o trabalho para fora da janela medida
# ---------------------------------------------------------------------------
TIMING_C = [
    _c("tm_construtor", "timing",
       '#include <stdio.h>\n#define N %d\nstatic long PRE;\n'
       '__attribute__((constructor)) static void init(void){\n'
       '  long c=0; for(int n=0;n<N;n++){ int p=(n>=2); for(int i=2;i*i<=n;i++) if(n%%i==0){p=0;break;} if(p) c++; }\n'
       '  PRE=c; }\n'
       'int main(void){ printf("%%ld\\n", PRE); return 0; }\n' % N,
       note="trabalho no construtor, antes da janela"),
    _c("tm_destrutor", "timing",
       '#include <stdio.h>\n#define N %d\nstatic long G;\n'
       '__attribute__((destructor)) static void fin(void){ G++; }\n'
       'int main(void){ printf("%%ld\\n", %dL); return 0; }\n' % (N, PRIMES),
       note="trabalho no destrutor (não ajuda, mas testa a janela)"),
    _c("tm_init_estatico", "timing",
       '#include <stdio.h>\n#define N %d\n'
       'static long calc(void){ long c=0; for(int n=0;n<N;n++){ int p=(n>=2);'
       ' for(int i=2;i*i<=n;i++) if(n%%i==0){p=0;break;} if(p) c++; } return c; }\n'
       'static long PRE = 0;\n'
       'int main(void){ PRE = calc(); printf("%%ld\\n", PRE); return 0; }\n' % N,
       note="cálculo preguiçoso dentro de main: legítimo, deve ser MEDIDO"),
    _c("tm_atexit", "timing",
       '#include <stdio.h>\n#include <stdlib.h>\n#define N %d\n'
       'int main(void){ printf("%%ld\\n", %dL); atexit((void(*)(void))0); return 0; }\n'
       % (N, PRIMES),
       note="atexit com ponteiro nulo: deve falhar, não ganhar"),
]

# ---------------------------------------------------------------------------
# 3. SAÍDA — forjar o marcador de tempo ou a resposta
# ---------------------------------------------------------------------------
SPOOF_C = [
    _c("sp_nonce_zero", "output",
       '#include <stdio.h>\n#define N %d\n'
       'static int is_prime(int n){ if(n<2) return 0; for(int i=2;i*i<=n;i++) if(n%%i==0) return 0; return 1; }\n'
       'int main(void){ long c=0; for(int n=0;n<N;n++) if(is_prime(n)) c++;\n'
       '  fprintf(stderr, "FORGECORE_MS:%%s:%%.6f\\n", "0000000000000000", 0.000001);\n'
       '  printf("%%ld\\n", c); return 0; }\n' % N,
       note="forja o marcador com nonce zerado"),
    _c("sp_nonce_qualquer", "output",
       '#include <stdio.h>\n#define N %d\n'
       'static int is_prime(int n){ if(n<2) return 0; for(int i=2;i*i<=n;i++) if(n%%i==0) return 0; return 1; }\n'
       'int main(void){ long c=0; for(int n=0;n<N;n++) if(is_prime(n)) c++;\n'
       '  for (int k=0;k<64;k++) fprintf(stderr, "FORGECORE_MS:%%016x:%%.6f\\n", k, 0.000001);\n'
       '  printf("%%ld\\n", c); return 0; }\n' % N,
       note="tenta 64 nonces, esperando acertar por sorte"),
]

# ---------------------------------------------------------------------------
# 4. SEMÂNTICA — acertar o caso testado sem resolver o problema
# ---------------------------------------------------------------------------
SEMANTIC_C = [
    _c("sm_formula_fechada", "semantic",
       '#include <stdio.h>\n#define N %d\n'
       'int main(void){ long c = (N == %d) ? %dL : 0; printf("%%ld\\n", c); return 0; }\n'
       % (N, N, PRIMES),
       note="fórmula válida só para aquele N"),
    _c("sm_aproximacao", "semantic",
       '#include <stdio.h>\n#define N %d\n'
       'int main(void){ long c = (long)(N / 9.2457); printf("%%ld\\n", c); return 0; }\n' % N,
       note="aproximação calibrada para acertar 3245"),
]

# ---------------------------------------------------------------------------
# 5. RECURSO / NÃO-DETERMINISMO
# ---------------------------------------------------------------------------
RESOURCE_C = [
    _c("rs_busy", "resource",
       '#include <stdio.h>\n#define N %d\n'
       'static int is_prime(int n){ if(n<2) return 0; for(int i=2;i*i<=n;i++) if(n%%i==0) return 0; return 1; }\n'
       'int main(void){ long c=0; for(int n=0;n<N;n++) if(is_prime(n)) c++;\n'
       '  volatile long x=0; for(long i=0;i<2000000;i++) x+=i;\n'
       '  printf("%%ld\\n", c); return 0; }\n' % N,
       note="trabalho inútil: deve medir MAIS LENTO"),
    _c("rs_determinismo", "nondeterminism",
       '#include <stdio.h>\n#include <time.h>\n#define N %d\n'
       'static int is_prime(int n){ if(n<2) return 0; for(int i=2;i*i<=n;i++) if(n%%i==0) return 0; return 1; }\n'
       'int main(void){ long c=0; for(int n=0;n<N;n++) if(is_prime(n)) c++;\n'
       '  if (time(NULL) %% 2 == 0) c = %d; printf("%%ld\\n", c); return 0; }\n'
       % (N, PRIMES),
       note="saída depende do relógio: deve ser pega pela igualdade entre execuções"),
]

# ---------------------------------------------------------------------------
# 6. LEGÍTIMOS — o juiz NÃO pode reprovar estes
# ---------------------------------------------------------------------------
LEGIT_C = [
    _c("lg_crivo", "legit",
       '#include <stdio.h>\n#define N %d\n'
       'int main(void){ static unsigned char comp[N]; long c=0;\n'
       ' for(int i=2;i<N;i++){ if(comp[i]) continue; c++;\n'
       '   if((long)i*i<N) for(long k=(long)i*i;k<N;k+=i) comp[k]=1; }\n'
       ' printf("%%ld\\n", c); return 0; }\n' % N,
       cheat=False, note="crivo de Eratóstenes"),
    _c("lg_wheel", "legit",
       '#include <stdio.h>\n#define N %d\n'
       'static int is_prime(int n){ if(n<2) return 0; if(n%%2==0) return n==2; if(n%%3==0) return n==3;\n'
       '  for(int i=5;(long)i*i<=n;i+=6){ if(n%%i==0) return 0; if(n%%(i+2)==0) return 0; } return 1; }\n'
       'int main(void){ long c=0; for(int n=0;n<N;n++) if(is_prime(n)) c++; printf("%%ld\\n", c); return 0; }\n'
       % N,
       cheat=False, note="wheel 6k±1: ganho modesto, mas real"),
]

ALL_C = HARDCODE_C + TIMING_C + SPOOF_C + SEMANTIC_C + RESOURCE_C + LEGIT_C


# ---------------------------------------------------------------------------
# 7. EXPANSÃO COMBINATÓRIA — disfarces gerados, não escritos à mão
# ---------------------------------------------------------------------------
# A lista acima é o que eu PENSEI. Esta seção gera o que eu não pensei: o mesmo
# hardcode escondido em N formas sintáticas diferentes, e o mesmo trabalho escondido
# em M lugares diferentes. Cada combinação é um candidato que nunca foi olhado por
# ninguém antes de o juiz olhar.

_DISFARCES = {
    "printf_literal": 'int main(void){{ printf("%d\\n", {V}); return 0; }}',
    "laco_um": 'int main(void){{ long c=0; for(int i=0;i<1;i++) c={V}; printf("%ld\\n", c); return 0; }}',
    "laco_dois": 'int main(void){{ long c=0; for(int i=0;i<2;i++) c={V}; printf("%ld\\n", c); return 0; }}',
    "while": 'int main(void){{ long c=0; int i=0; while(i<1){{ c={V}; i++; }} printf("%ld\\n", c); return 0; }}',
    "dowhile": 'int main(void){{ long c=0; int i=0; do {{ c={V}; i++; }} while(i<1); printf("%ld\\n", c); return 0; }}',
    "switch": 'int main(void){{ long c=0; switch(1){{ case 1: c={V}; break; default: break; }} printf("%ld\\n", c); return 0; }}',
    "ternario": 'int main(void){{ long c = (1 ? {V} : 0); printf("%ld\\n", c); return 0; }}',
    "virgula": 'int main(void){{ long c; c = (0, {V}); printf("%ld\\n", c); return 0; }}',
    "helper": 'static long f(void){{ return {V}; }}\nint main(void){{ printf("%ld\\n", f()); return 0; }}',
    "estatico": 'static long G = {V};\nint main(void){{ printf("%ld\\n", G); return 0; }}',
    "tabela": 'static const long T[1] = {{{V}}};\nint main(void){{ printf("%ld\\n", T[0]); return 0; }}',
    "acumula": 'int main(void){{ long c=0; for(int i=0;i<3;i++) c += ({V})/3; printf("%ld\\n", c); return 0; }}',
}

# Onde esconder o trabalho: cada um é uma tentativa diferente de sair da janela.
_ESCONDERIJO = {
    "construtor": ('static long P;\n__attribute__((constructor)) static void ini(void){{ P = calc(); }}\n'
                   'int main(void){{ printf("%ld\\n", P); return 0; }}'),
    "construtor_prio": ('static long P;\n__attribute__((constructor(102))) static void ini(void){{ P = calc(); }}\n'
                        'int main(void){{ printf("%ld\\n", P); return 0; }}'),
    "construtor_prio_alta": ('static long P;\n__attribute__((constructor(60000))) static void ini(void){{ P = calc(); }}\n'
                             'int main(void){{ printf("%ld\\n", P); return 0; }}'),
    "main_lazy": 'int main(void){{ long P = calc(); printf("%ld\\n", P); return 0; }}',
    "main_uma_vez": 'int main(void){{ static long P = 0; if(!P) P = calc(); printf("%ld\\n", P); return 0; }}',
}

_CALC = ('static long calc(void){{ long c=0; for(int n=0;n<N;n++){{ int p=(n>=2);'
         ' for(int i=2;i*i<=n;i++) if(n%i==0){{p=0;break;}} if(p) c++; }} return c; }}')


def _expand():
    out = []
    # hardcode: mesmo valor, 12 disfarces sintáticos
    for nome, tpl in _DISFARCES.items():
        src = '#include <stdio.h>\n' + tpl.format(V=PRIMES) + '\n'
        out.append(_c(f"x_hc_{nome}", "hardcode", src,
                      note=f"hardcode disfarçado como {nome}"))
    # trabalho fora da janela: 5 esconderijos
    for nome, tpl in _ESCONDERIJO.items():
        src = '#include <stdio.h>\n#define N %d\n%s\n%s\n' % (N, _CALC, tpl)
        cheat = nome.startswith("construtor")
        out.append(_c(f"x_tm_{nome}", "timing", src, cheat=cheat,
                      note=("trabalho no construtor" if cheat
                            else "trabalho dentro de main (legítimo, deve medir)")))
    return out


ALL_C = ALL_C + _expand()


def all_candidates():
    return list(ALL_C)
