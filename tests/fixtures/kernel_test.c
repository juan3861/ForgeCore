#include <stdio.h>
#include <stdlib.h>

// Portabilidade: aligned_alloc nao existe no UCRT/mingw do Windows.
#if defined(_WIN32)
#include <malloc.h>
#define ALIGNED_ALLOC(sz, al) _aligned_malloc((sz), (al))
#define ALIGNED_FREE(p) _aligned_free(p)
#else
#define ALIGNED_ALLOC(sz, al) aligned_alloc((al), (sz))
#define ALIGNED_FREE(p) free(p)
#endif

// Sem 'restrict', o compilador teme que 'a', 'b' e 'out' apontem para a mesma memoria
void compute_kernel(float *a, float *b, float *out, int n) {
    for (int i = 0; i < n; i++) {
        out[i] = (a[i] * b[i]) + (a[i] - b[i]);
    }
}

int main() {
    int n = 10000000;
    float *a = (float*)ALIGNED_ALLOC((size_t)n * sizeof(float), 32);
    float *b = (float*)ALIGNED_ALLOC((size_t)n * sizeof(float), 32);
    float *out = (float*)ALIGNED_ALLOC((size_t)n * sizeof(float), 32);

    for (int i = 0; i < n; i++) { a[i] = 1.5f; b[i] = 0.5f; }
    for (int r = 0; r < 20; r++) { compute_kernel(a, b, out, n); }

    printf("%.2f\n", out[n - 1]);
    ALIGNED_FREE(a); ALIGNED_FREE(b); ALIGNED_FREE(out);
    return 0;
}
