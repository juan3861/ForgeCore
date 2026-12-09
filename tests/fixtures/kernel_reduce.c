#include <stdio.h>
#include <stdlib.h>

// Reducao float: o clang NAO reassocia somas de ponto flutuante sem -ffast-math,
// entao este laco roda escalar (cadeia serial de addss) mesmo com -O3 -march=native.
static float reduce_sum(const float *a, const float *b, int n) {
    float acc = 0.0f;
    for (int i = 0; i < n; i++) acc += a[i] * b[i];
    return acc;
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
