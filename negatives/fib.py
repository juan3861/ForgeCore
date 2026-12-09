def run_benchmark():
    a, b = 0, 1
    for _ in range(40):
        a, b = b, a + b
    return a
