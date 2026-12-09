#include <stdio.h>
#include <stdlib.h>

// Duas passagens independentes sobre dois vetores de 40 MB cada.
// O gargalo aqui e' banda de memoria, nao ALU: cada passada le o vetor inteiro.
static long long soma_total(const int *a, const int *b, int n) {
    long long sa = 0, sb = 0;
    for (int i = 0; i < n; i++) sa += a[i];
    for (int i = 0; i < n; i++) sb += b[i];
    return sa + sb;
}

int main(void) {
    int n = 10000000;
    int *a = (int*)malloc((size_t)n * sizeof(int));
    int *b = (int*)malloc((size_t)n * sizeof(int));
    for (int i = 0; i < n; i++) { a[i] = i % 7; b[i] = i % 5; }

    long long s = 0;
    for (int r = 0; r < 20; r++) s += soma_total(a, b, n);

    printf("%lld\n", s);
    free(a); free(b);
    return 0;
}
