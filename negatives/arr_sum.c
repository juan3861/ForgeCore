#include <stdio.h>
int main(void) {
    double a[4] = {1.0, 2.0, 3.0, 4.0};
    double s = 0.0;
    for (int i = 0; i < 4; i++) s += a[i];
    printf("%.2f\n", s);
    return 0;
}
