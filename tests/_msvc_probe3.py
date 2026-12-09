import subprocess

VCVARS = (r"C:\Program Files (x86)\Microsoft Visual Studio\2022\BuildTools"
          r"\VC\Auxiliary\Build\vcvars64.bat")

p = subprocess.run(["cmd", "/c", f'call "{VCVARS}" && where cl'],
                   capture_output=True, encoding="cp850", errors="replace")
out = ((p.stdout or "") + (p.stderr or "")).strip().splitlines()
print("rc =", p.returncode)
for line in out[-12:]:
    print("  ", line[:120])
