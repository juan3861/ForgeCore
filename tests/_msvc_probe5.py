import glob
import os
import subprocess
import tempfile
import time

MSVC_ROOT = r"C:\Program Files (x86)\Microsoft Visual Studio\2022\BuildTools\VC\Tools\MSVC"
KITS = r"C:\Program Files (x86)\Windows Kits\10"

msvc = sorted(glob.glob(os.path.join(MSVC_ROOT, "*")))[-1]
sdk_inc = sorted(glob.glob(os.path.join(KITS, "Include", "*")))[-1]
sdk_lib = sorted(glob.glob(os.path.join(KITS, "Lib", "*")))[-1]

CL = os.path.join(msvc, "bin", "Hostx64", "x64", "cl.exe")
env = dict(os.environ)
env["INCLUDE"] = ";".join([
    os.path.join(msvc, "include"),
    os.path.join(sdk_inc, "ucrt"),
    os.path.join(sdk_inc, "um"),
    os.path.join(sdk_inc, "shared"),
])
env["LIB"] = ";".join([
    os.path.join(msvc, "lib", "x64"),
    os.path.join(sdk_lib, "ucrt", "x64"),
    os.path.join(sdk_lib, "um", "x64"),
])
env["PATH"] = os.path.dirname(CL) + os.pathsep + env["PATH"]

print("cl :", CL, os.path.exists(CL))
print("sdk:", sdk_inc)

d = tempfile.mkdtemp()
src = os.path.join(d, "t.c")
exe = os.path.join(d, "t.exe")
open(src, "w").write('#include <stdio.h>\nint main(void){ printf("%d\\n", 42); return 0; }\n')

t0 = time.time()
p = subprocess.run([CL, "/O2", "/nologo", src, f"/Fe:{exe}"],
                   capture_output=True, encoding="cp850", errors="replace", env=env)
print(f"compilar: {(time.time()-t0)*1000:.0f}ms rc={p.returncode}")
print((p.stdout or "").strip()[:300])

if os.path.exists(exe):
    t0 = time.time()
    r = subprocess.run([exe], capture_output=True, text=True)
    print(f"executar: {(time.time()-t0)*1000:.0f}ms saida={r.stdout.strip()}")
