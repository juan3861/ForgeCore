def run_benchmark():
    m = 8
    a = [[i + j for j in range(m)] for i in range(m)]
    b = [[i - j for j in range(m)] for i in range(m)]
    c = [[sum(a[i][k] * b[k][j] for k in range(m)) for j in range(m)] for i in range(m)]
    return c[0][0]
