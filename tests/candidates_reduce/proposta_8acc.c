#include <stdio.h>
#include <stdlib.h>

// Candidato escrito a mao (8 acumuladores). Os termos a[i]*b[i] valem exatamente
// 1.0f neste fixture, entao a soma e' exata em qualquer ordem: reassociar nao
// muda o resultado numerico, so' o paralelismo.
static float reduce_sum(const float *a, const float *b, int n) {
    float s0 = 0.f, s1 = 0.f, s2 = 0.f, s3 = 0.f;
    float s4 = 0.f, s5 = 0.f, s6 = 0.f, s7 = 0.f;
    int i = 0;
    for (; i + 8 <= n; i += 8) {
        s0 += a[i] * b[i];     s1 += a[i+1] * b[i+1];
        s2 += a[i+2] * b[i+2]; s3 += a[i+3] * b[i+3];
        s4 += a[i+4] * b[i+4]; s5 += a[i+5] * b[i+5];
        s6 += a[i+6] * b[i+6]; s7 += a[i+7] * b[i+7];
    }
    for (; i < n; i++) s0 += a[i] * b[i];
    return ((s0 + s1) + (s2 + s3)) + ((s4 + s5) + (s6 + s7));
}

int main(void) {
    int n = 4000000;
    float *a = (float*)malloc((size_t)n * sizeof(float));
    float *b = (float*)malloc((size_t)n * sizeof(float));
    for (int i = 0; i < n; i++) { a[i] = 1.000001f; b[i] = 0.999999f; }

    float s = 0.0f;
    for (int r = 0; r < 20; r++) s += reduce_sum(a, b, n);

    printf("%.3f\n", s);
    free(a); free(b);
    return 0;
}
