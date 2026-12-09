import os
import subprocess
import tempfile
import time

VCVARS = (r"C:\Program Files (x86)\Microsoft Visual Studio\2022\BuildTools"
          r"\VC\Auxiliary\Build\vcvars64.bat")

SRC = '#include <stdio.h>\nint main(void){ printf("%d\\n", 42); return 0; }\n'

d = tempfile.mkdtemp()
src = os.path.join(d, "t.c")
exe = os.path.join(d, "t.exe")
open(src, "w").write(SRC)

cmdline = f'call "{VCVARS}" >nul 2>&1 && cl /O2 /nologo "{src}" /Fe:"{exe}"'
t0 = time.time()
p = subprocess.run(["cmd", "/c", cmdline], capture_output=True, text=True)
dt = (time.time() - t0) * 1000
print(f"compilar: {dt:.0f}ms  rc={p.returncode}")
print("stdout:", (p.stdout or "").strip()[:200])
print("stderr:", (p.stderr or "").strip()[:200])

if os.path.exists(exe):
    t0 = time.time()
    r = subprocess.run([exe], capture_output=True, text=True)
    print(f"executar: {(time.time()-t0)*1000:.0f}ms  saida={r.stdout.strip()}")
else:
    print("binário não gerado")
