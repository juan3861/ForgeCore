import subprocess

VCVARS = (r"C:\Program Files (x86)\Microsoft Visual Studio\2022\BuildTools"
          r"\VC\Auxiliary\Build\vcvars64.bat")

for label, cmd in (
    ("vcvars cru", f'call "{VCVARS}"'),
    ("where cl", f'call "{VCVARS}" && where cl'),
):
    p = subprocess.run(["cmd", "/c", cmd], capture_output=True, text=True)
    out = ((p.stdout or "") + (p.stderr or "")).strip().splitlines()
    print(f"--- {label} rc={p.returncode}")
    for line in out[-6:]:
        print("   ", line[:110])
