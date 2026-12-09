import glob
import os
import subprocess
import tempfile
import time

CLANG = r"F:\tools\llvm-mingw-20260922-ucrt-x86_64\bin\clang.exe"
GCC = r"F:\tools\gcc-16.2.0\mingw64\bin\gcc.exe"
MSVC_ROOT = r"C:\Program Files (x86)\Microsoft Visual Studio\2022\BuildTools\VC\Tools\MSVC"
KITS = r"C:\Program Files (x86)\Windows Kits\10"
msvc = sorted(glob.glob(os.path.join(MSVC_ROOT, "*")))[-1]
sdk_inc = sorted(glob.glob(os.path.join(KITS, "Include", "*")))[-1]
sdk_lib = sorted(glob.glob(os.path.join(KITS, "Lib", "*")))[-1]
CL = os.path.join(msvc, "bin", "Hostx64", "x64", "cl.exe")

MSVC_ENV = dict(os.environ)
MSVC_ENV["INCLUDE"] = ";".join([os.path.join(msvc, "include"),
                                os.path.join(sdk_inc, "ucrt"),
                                os.path.join(sdk_inc, "um"),
                                os.path.join(sdk_inc, "shared")])
MSVC_ENV["LIB"] = ";".join([os.path.join(msvc, "lib", "x64"),
                            os.path.join(sdk_lib, "ucrt", "x64"),
                            os.path.join(sdk_lib, "um", "x64")])
MSVC_ENV["PATH"] = os.path.dirname(CL) + os.pathsep + MSVC_ENV["PATH"]

KERNELS = {
    "reducao float": "tests/fixtures/kernel_reduce.c",
    "reducao int+ptr": "tests/fixtures/kernel_test.c",
    "fusao de lacos": "tests/fixtures/kernel_merge.c",
}


def build(name, src, d):
    exe = os.path.join(d, f"k_{name}.exe")
    if name == "clang":
        cmd = [CLANG, "-O3", "-march=native", src, "-o", exe]
        env = None
    elif name == "gcc":
        cmd = [GCC, "-O3", "-march=native", src, "-o", exe]
        env = None
    else:
        cmd = [CL, "/O2", "/arch:AVX2", "/nologo", src, f"/Fe:{exe}"]
        env = MSVC_ENV
    p = subprocess.run(cmd, capture_output=True, encoding="cp850",
                       errors="replace", env=env)
    return (exe, None) if p.returncode == 0 and os.path.exists(exe) else (None, (p.stdout or "")[:150])


def run(exe, n=5):
    subprocess.run([exe], capture_output=True)
    ts = []
    for _ in range(n):
        t0 = time.perf_counter()
        r = subprocess.run([exe], capture_output=True, text=True)
        ts.append((time.perf_counter() - t0) * 1000)
    return min(ts), r.stdout.strip()


print(f"{'kernel':18s} {'clang':>9s} {'gcc':>9s} {'msvc':>9s}  vencedor  saidas")
for label, src in KERNELS.items():
    d = tempfile.mkdtemp()
    row = {}
    outs = set()
    for name in ("clang", "gcc", "msvc"):
        exe, err = build(name, src, d)
        if not exe:
            row[name] = None
            continue
        t, out = run(exe)
        row[name] = t
        outs.add(out)
    cells = " ".join(f"{(row[n] if row[n] else 0):8.1f}" for n in ("clang", "gcc", "msvc"))
    valid = {n: v for n, v in row.items() if v}
    win = min(valid, key=valid.get) if valid else "?"
    same = "iguais" if len(outs) == 1 else "DIVERGEM"
    print(f"{label:18s} {cells}  {win:8s}  {same}")
