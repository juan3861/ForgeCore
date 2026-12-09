"""Prova do harness instrumentado: mede o kernel DENTRO do processo.

O spawn custa ~115ms neste host (camada de seguranca intercepta cada execucao),
entao um kernel de 3ms some no ruido. Constructor/destructor medem so a janela
de main() e reportam por stderr -- o startup sai da conta por construcao,
nao por estimativa (a estimativa ja foi testada e revertida).
"""
import os
import subprocess
import tempfile
import statistics

CLANG = "F:/tools/llvm-mingw-20260922-ucrt-x86_64/bin/clang.exe"
GCC = "F:/tools/gcc-16.2.0/mingw64/bin/gcc.exe"

PROBE = r"""
/* Sem <windows.h>: incluir depois do codigo do usuario injeta macros que quebram
   identificadores comuns (medido: `#define N 30000` deixou de compilar).
   Declaramos as duas funcoes do kernel32 direto; LARGE_INTEGER tem 8 bytes. */
__declspec(dllimport) int __stdcall QueryPerformanceFrequency(long long *);
__declspec(dllimport) int __stdcall QueryPerformanceCounter(long long *);
#include <stdio.h>
static long long __fc_a, __fc_b, __fc_f;
__attribute__((constructor)) static void __fc_start(void) {
    QueryPerformanceFrequency(&__fc_f);
    QueryPerformanceCounter(&__fc_a);
}
__attribute__((destructor)) static void __fc_end(void) {
    QueryPerformanceCounter(&__fc_b);
    double __fc_ms = (double)(__fc_b - __fc_a) * 1000.0 / (double)__fc_f;
    fprintf(stderr, "FORGECORE_MS %.6f\n", __fc_ms);
}
"""

SRC = r"""#include <stdio.h>
#include <time.h>
#define N 30000
static int is_prime(int n){ if(n<2) return 0; for(int i=2;i*i<=n;i++) if(n%i==0) return 0; return 1; }
int main(void){
    long c=0;
    for(int n=0;n<N;n++) if(is_prime(n)) c++;
    printf("%ld\n", c);
    return 0;
}
"""

SRC_FAST = r"""#include <stdio.h>
#include <time.h>
#include <math.h>
#define N 30000
int main(void){
    /* crivo: ~2x mais rapido que trial division */
    static unsigned char comp[N+1];
    long c=0;
    for(int i=2;i<=N;i++){
        if(!comp[i]){ c++; if((long)i*i<=N) for(long j=(long)i*i;j<=N;j+=i) comp[j]=1; }
    }
    printf("%ld\n", c);
    return 0;
}
"""


def build(cc, src, d, name):
    s = os.path.join(d, name + ".c")
    with open(s, "w", encoding="utf-8") as f:
        f.write(src + PROBE)
    b = os.path.join(d, name + ".exe")
    p = subprocess.run([cc, "-O2", s, "-o", b], capture_output=True, text=True)
    if p.returncode != 0:
        print("  compile FAIL:", p.stderr[:400])
        return None
    return b


def run(b):
    t0 = __import__("time").perf_counter()
    p = subprocess.run([b], capture_output=True, text=True)
    wall = (__import__("time").perf_counter() - t0) * 1000
    km = None
    for line in p.stderr.splitlines():
        if line.startswith("FORGECORE_MS"):
            km = float(line.split()[1])
    return p.stdout.strip(), km, wall


for cc, tag in ((CLANG, "clang"), (GCC, "gcc")):
    d = tempfile.mkdtemp()
    bb = build(cc, SRC, d, "base")
    bf = build(cc, SRC_FAST, d, "fast")
    if not bb or not bf:
        continue
    run(bb); run(bf)  # aquecimento
    kb, kf, wb, wf = [], [], [], []
    for _ in range(5):
        o1, k1, w1 = run(bb)
        o2, k2, w2 = run(bf)
        kb.append(k1); kf.append(k2); wb.append(w1); wf.append(w2)
    print(f"[{tag}] out={o1}=={o2} -> {o1 == o2}")
    print(f"  kernel  base {statistics.median(kb):7.3f}ms  fast {statistics.median(kf):7.3f}ms"
          f"  ratio {statistics.median(kb)/statistics.median(kf):.3f}x")
    print(f"  wall    base {statistics.median(wb):7.3f}ms  fast {statistics.median(wf):7.3f}ms"
          f"  ratio {statistics.median(wb)/statistics.median(wf):.3f}x")
    print(f"  spread kernel base min/max {min(kb):.3f}/{max(kb):.3f}")
