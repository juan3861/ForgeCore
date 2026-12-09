def run_benchmark():
    # Exemplo de gargalo clássico para teste
    total = 0
    for i in range(1, 50000):
        total += i * i
    return total
