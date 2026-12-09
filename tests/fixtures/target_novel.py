def run_benchmark():
    # Soma dos pares até 300000, com filtro condicional por elemento
    total = 0
    for x in range(1, 300001):
        if x % 2 == 0:
            total += x
    return total
