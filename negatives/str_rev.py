def run_benchmark():
    s = "abcdef"
    out = ""
    for i in range(len(s) - 1, -1, -1):
        out += s[i]
    return out
