"""Sonda: de onde vem o custo de ~180ms por execucao de binario neste host."""
import os, subprocess, tempfile, time, statistics, shutil

cc = "F:/tools/llvm-mingw-20260922-ucrt-x86_64/bin/clang.exe"
src = "#include <stdio.h>\nint main(void){printf(\"x\\n\");return 0;}\n"


def build(d, name="e"):
    s = os.path.join(d, name + ".c")
    with open(s, "w") as f:
        f.write(src)
    b = os.path.join(d, name + ".exe")
    subprocess.run([cc, "-O2", s, "-o", b], capture_output=True)
    return b


def bench(b, n=25, pipe=True):
    ts = []
    for _ in range(n):
        t0 = time.perf_counter()
        if pipe:
            subprocess.run([b], capture_output=True, text=True)
        else:
            subprocess.run([b], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        ts.append((time.perf_counter() - t0) * 1000)
    ts.sort()
    return ts[0], statistics.median(ts), ts[-1]


d1 = tempfile.mkdtemp()
b1 = build(d1)
print("C: temp   min/med/max  %.1f %.1f %.1f" % bench(b1))

d2 = "F:/tools/forge_core/workspace/_probe"
os.makedirs(d2, exist_ok=True)
b2 = build(d2)
print("F: dir    min/med/max  %.1f %.1f %.1f" % bench(b2))

print("F: nopipe min/med/max  %.1f %.1f %.1f" % bench(b2, pipe=False))

# Quanto custa apenas criar/encerrar um processo conhecido do sistema?
ts = []
for _ in range(15):
    t0 = time.perf_counter()
    subprocess.run(["C:/Windows/System32/where.exe", "clang"], capture_output=True)
    ts.append((time.perf_counter() - t0) * 1000)
ts.sort()
print("where.exe min/med/max  %.1f %.1f %.1f" % (ts[0], statistics.median(ts), ts[-1]))

shutil.rmtree(d1, ignore_errors=True)
