import glob
import json
import os
import shutil
import sys

sys.path.insert(0, ".")

from orchestrator import ForgeCoreOrchestrator


class P:
    def __init__(self, code):
        self.code = code

    def propose_parallel_candidates(self, *a, **k):
        return [("8acc", self.code)]

    def _call_local_llm(self, *a, **k):
        return ""


for p in glob.glob("skills/skill_*_auto.py"):
    os.replace(p, "F:/tools/.trash_forgecore/" + os.path.basename(p))

shutil.copy("tests/fixtures/kernel_reduce.c", "workspace/kernel_reduce.c")
e = ForgeCoreOrchestrator("manifest.json")
e.set_proposer(P(open("tests/candidates_reduce/proposta_8acc.c", encoding="utf-8").read()))
r = e.optimize_native_module("workspace/kernel_reduce.c", lang="c", max_rounds=1)
print("RESULTADO:", r)

side = "workspace/kernel_reduce.c.build.json"
if os.path.exists(side):
    print("sidecar:", json.dumps(json.load(open(side, encoding="utf-8")), indent=2))
else:
    print("sidecar AUSENTE")
