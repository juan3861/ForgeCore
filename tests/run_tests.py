#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Bancada de testes do ForgeCore: exercita os 5 estágios e reporta PASS/FAIL."""

import ast
import inspect
import json
import os
import shutil
import socket
import subprocess
import sys
import time
import traceback
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
os.chdir(ROOT)
sys.path.insert(0, str(ROOT))

RESULTS = []


def check(name, cond, detail=""):
    RESULTS.append((name, bool(cond), detail))
    tag = "PASS" if cond else "FAIL"
    print(f"  [{tag}] {name}" + (f" :: {detail}" if detail else ""))
    return bool(cond)


def section(title):
    print(f"\n=== {title} ===")


def find_cc():
    for c in ("gcc", "clang"):
        p = shutil.which(c)
        if p:
            return p
    for cand in (
        r"F:\tools\llvm-mingw-20260922-ucrt-x86_64\bin\clang.exe",
        r"C:\Program Files\LLVM\bin\clang.exe",
    ):
        if os.path.exists(cand):
            return cand
    return None


CC = find_cc()
os.environ["FORGECORE_CC"] = CC or ""

from orchestrator import (  # noqa: E402
    FileProposer,
    ForgeCoreOrchestrator,
    ImmutableManifest,
    SecurityWatchdog,
    path_is_within,
)
from ast_federator import ASTRepositoryFederator  # noqa: E402
from native_verifier import NativeSIMDVerifier  # noqa: E402
from stub_llm_server import add_restrict  # noqa: E402

FIX = ROOT / "tests" / "fixtures"
WS = ROOT / "workspace"
TRASH = ROOT.parent / ".trash_forgecore"


def discard(path):
    """Renomeia para a lixeira no MESMO volume. Alguns ambientes interceptam
    unlink de arquivos de código e travam o processo; rename nao passa por isso."""
    try:
        TRASH.mkdir(parents=True, exist_ok=True)
        os.replace(path, TRASH / f"{Path(path).name}.{int(time.time() * 1000)}")
    except OSError:
        pass


def reset_workspace():
    for p in WS.glob("*"):
        if p.is_file():
            discard(p)


def clean_auto_skills():
    for p in (ROOT / "skills").glob("skill_*_auto.py"):
        discard(p)


def find_free_port():
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


STUB_PORT = find_free_port()


def wait_port(host="127.0.0.1", port=None, tries=60):
    target_port = int(port or STUB_PORT)
    for _ in range(tries):
        with socket.socket() as s:
            s.settimeout(0.2)
            if s.connect_ex((host, target_port)) == 0:
                return True
        time.sleep(0.1)
    return False


# ---------------------------------------------------------------------
section("T1 - Estágio 0: manifesto e watchdog")
m = ImmutableManifest("manifest.json")
wd = SecurityWatchdog(m)
check("manifesto carrega", m.data["project_name"] == "ForgeCore_Autonomous_Engine")
check("aceita código limpo", wd.inspect_code("x = 1\n")[0])
check("bloqueia import socket", not wd.inspect_code("import socket\n")[0])
check("bloqueia from os import remove", not wd.inspect_code("from os import remove\n")[0])
check("bloqueia os.system()", not wd.inspect_code("import os\nos.system('dir')\n")[0])
check("bloqueia shutil.rmtree", not wd.inspect_code("import shutil\nshutil.rmtree('x')\n")[0])
check("bloqueia token de shell", not wd.inspect_code("cmd = 'rm -rf /'\n")[0])
check("bloqueia sintaxe inválida", not wd.inspect_code("def (:\n")[0])
check("sandbox aceita ./workspace", path_is_within(WS / "a.py", WS))
check("sandbox rejeita workspace_evil", not path_is_within(ROOT / "workspace_evil" / "a.py", WS))

# ---------------------------------------------------------------------
section("T2 - Estágio 1: skill file resolve com 0 tokens")
reset_workspace()
clean_auto_skills()
shutil.copy(FIX / "target_module.py", WS / "target_module.py")
# Manifest só-clang: isola o eixo CÓDIGO do eixo COMPILADOR. Com o portfólio
# completo, o GCC já faz a reassociação e o truque dos acumuladores deixa de ser
# necessário — o que é o achado, não um bug. Os testes de código usam este.
_only_clang = json.loads((ROOT / "manifest.json").read_text(encoding="utf-8"))
_only_clang["native_toolchain"]["compilers"] = [
    c for c in _only_clang["native_toolchain"]["compilers"] if c["name"] == "clang"]
_only_clang["llm_endpoint"]["url"] = f"http://127.0.0.1:{STUB_PORT}/v1/chat/completions"
(ROOT / "tests/tmp_manifest_clang.json").write_text(
    json.dumps(_only_clang), encoding="utf-8")

engine = ForgeCoreOrchestrator("tests/tmp_manifest_clang.json")
rep = engine.process_target(str(WS / "target_module.py"))
check("resolvido no Estágio 1", rep["stage"] == 1, f"stage={rep['stage']}")
check("speedup >= 100x", rep.get("score", 0) >= 100, f"score={rep.get('score')}")
new_src = (WS / "target_module.py").read_text(encoding="utf-8")
check("código reescrito pela fórmula fechada", "// 6" in new_src)
ns = {}
exec(compile(new_src, "target", "exec"), ns)
check("resultado idêntico ao original", ns["run_benchmark"]() == sum(i * i for i in range(1, 50000)))

# ---------------------------------------------------------------------
section("T3 - Estágio 1 expandido: federação de repositórios via AST")
fed = ASTRepositoryFederator()
code = fed.federate(
    [
        ("alpha", str(ROOT / "tests/repos/alpha.py"), ["alpha_pipeline"]),
        ("beta", str(ROOT / "tests/repos/beta.py"), ["beta_pipeline"]),
    ],
    str(WS / "federated.py"),
)
check("colisão de 'helper' resolvida por namespace", "beta__helper" in code)
check("ambos os pipelines preservados", "alpha_pipeline" in code and "beta_pipeline" in code)
ns = {}
exec(compile(code, "federated", "exec"), ns)
check("alpha_pipeline([1,2]) == [2,4]", ns["alpha_pipeline"]([1, 2]) == [2, 4], str(ns["alpha_pipeline"]([1, 2])))
check("beta_pipeline([1,2]) == [101,102]", ns["beta_pipeline"]([1, 2]) == [101, 102], str(ns["beta_pipeline"]([1, 2])))

# ---------------------------------------------------------------------
section("T4 - Estágio 3 expandido: verificador nativo SIMD")
FINDINGS = []
if not CC:
    check("compilador C encontrado", False, "sem gcc/clang no PATH")
else:
    print(f"  compilador: {CC}")
    nv = NativeSIMDVerifier(cc=CC, reps=5)
    base_c = (FIX / "kernel_test.c").read_text(encoding="utf-8")
    cand_c = add_restrict(base_c)
    t0 = time.perf_counter()
    res = nv.evaluate_native(base_c, cand_c, lang="c")
    dt = (time.perf_counter() - t0) * 1000
    print(f"  {res['log']}")
    check("família de compilador detectada", nv.family in ("clang", "gcc"), nv.family)
    check("candidato válido (paridade de saída)", res["valid"])
    if res["valid"]:
        tb, tc = res["telemetry_baseline"], res["telemetry"]
        print(f"  telemetria baseline: vec={tb['loops_vectorized']} missed={tb['loops_missed']} simd={tb['simd_instructions']}")
        print(f"  telemetria candidato: vec={tc['loops_vectorized']} missed={tc['loops_missed']} simd={tc['simd_instructions']}")
        check("telemetria SIMD coletada", tc["simd_instructions"] > 0, str(tc["simd_instructions"]))
        check("relatório de vetorização lido", (tc["loops_vectorized"] + tc["loops_missed"]) > 0)
        FINDINGS.append(
            f"restrict em clang: {tb['simd_instructions']} -> {tc['simd_instructions']} instruções SIMD, "
            f"speedup {res['speedup']}x (baseline já vetorizado: {tb['loops_vectorized']} loop(s))"
        )

    # Calibração nula: o mesmo binário contra ele mesmo. Mede o piso de ruído do host.
    null = nv.evaluate_native(base_c, base_c, lang="c")
    if null["valid"]:
        FINDINGS.append(f"calibração nula (A vs A, binários idênticos): {null['speedup']}x")
        check("piso de ruído do host < 1.15x", null["speedup"] < 1.15, f"{null['speedup']}x")

    # Controle negativo: o juiz não pode aceitar código com saída diferente
    wrong_c = cand_c.replace(
        "out[i] = (a[i] * b[i]) + (a[i] - b[i]);", "out[i] = (a[i] * b[i]);"
    )
    res_w = nv.evaluate_native(base_c, wrong_c, lang="c")
    check("rejeita candidato com saída divergente", not res_w["valid"], res_w["log"][:60])
    check("tempo do teste nativo < 120s", dt < 120000, f"{dt:.0f}ms")

# ---------------------------------------------------------------------
section("T5 - Estágios 2+3+4: loop fechado com servidor de inferência")
stub = subprocess.Popen([sys.executable, str(ROOT / "stub_llm_server.py"), "--port", str(STUB_PORT)],
                        cwd=str(ROOT), stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
try:
    up = wait_port(port=STUB_PORT)
    check(f"servidor de inferência responde em :{STUB_PORT}", up)
    if up:
        reset_workspace()
        clean_auto_skills()
        shutil.copy(FIX / "target_novel.py", WS / "target_novel.py")
        engine2 = ForgeCoreOrchestrator("tests/tmp_manifest_clang.json")
        rep2 = engine2.process_target(str(WS / "target_novel.py"))
        check("resolvido nos Estágios 2/3", rep2["stage"] == 3, f"stage={rep2['stage']}")
        check("speedup >= 1.15x (min_speedup_ratio)", rep2.get("score", 0) >= 1.15, f"score={rep2.get('score')}")
        skill = rep2.get("skill")
        check("skill file destilado e validado", bool(skill) and os.path.exists(skill or ""), str(skill))

        # -----------------------------------------------------------------
        section("T6 - Efeito composto: mesmo problema na segunda vez = 0 tokens")
        shutil.copy(FIX / "target_novel.py", WS / "target_novel.py")
        engine3 = ForgeCoreOrchestrator("tests/tmp_manifest_clang.json")
        rep3 = engine3.process_target(str(WS / "target_novel.py"))
        check("resolvido no Estágio 1 (sem LLM)", rep3["stage"] == 1, f"stage={rep3['stage']}")
        check("speedup >= 1.15x via skill", rep3.get("score", 0) >= 1.15, f"score={rep3.get('score')}")
        check("scan abaixo de 100ms", rep3.get("scan_ms", 1e9) < 100, f"{rep3.get('scan_ms')}ms")
        final = (WS / "target_novel.py").read_text(encoding="utf-8")
        ns = {}
        exec(compile(final, "t", "exec"), ns)
        check("resultado preservado", ns["run_benchmark"]() == sum(x for x in range(1, 300001) if x % 2 == 0))

        # -----------------------------------------------------------------
        section("T7 - Estágio 3 nativo dentro do orquestrador (loop estilo Argon)")
        if CC:
            shutil.copy(FIX / "kernel_test.c", WS / "kernel_test.c")
            before_c = (WS / "kernel_test.c").read_text(encoding="utf-8")
            engine4 = ForgeCoreOrchestrator("tests/tmp_manifest_clang.json")
            rep4 = engine4.optimize_native_module(str(WS / "kernel_test.c"), lang="c", max_rounds=1)
            after_c = (WS / "kernel_test.c").read_text(encoding="utf-8")
            check("loop nativo roda e devolve veredito", rep4["stage"] in (0, 3), f"stage={rep4['stage']}")
            if rep4["stage"] == 3:
                check("aceito só com ganho real (>1.05x)", rep4["score"] > 1.05, f"score={rep4['score']}")
                check("restrict injetado no arquivo", "__restrict" in after_c)
            else:
                check("recusou melhoria nula e não tocou no arquivo", after_c == before_c)
                FINDINGS.append(
                    "juiz nativo recusou os 3 candidatos: nenhum superou o baseline "
                    "(o baseline já é vetorizado pelo clang)"
                )
            final_c = (WS / "kernel_test.c").read_text(encoding="utf-8")
            # Compilar e executar, não cronometrar: comparar X com X pelo juiz de
            # tempo é frágil e não prova nada sobre o arquivo continuar válido.
            import tempfile as _tf  # noqa: E402
            with _tf.TemporaryDirectory() as _d:
                _ok_c, _bin_c, _tel_c = nv._compile_and_analyze_c(final_c, _d)
                _ok_run, _ms_run, _out_run = nv._run_once(_bin_c) if _ok_c else (False, 0.0, "")
            check("arquivo C permanece compilável e executável", _ok_c and _ok_run,
                  f"compila={_ok_c} executa={_ok_run} saida={_out_run[:20]}")

            # -----------------------------------------------------------------
            section("T8 - Loop nativo aceitando um ganho REAL (redução float)")
            shutil.copy(FIX / "kernel_reduce.c", WS / "kernel_reduce.c")
            engine5 = ForgeCoreOrchestrator("tests/tmp_manifest_clang.json")
            rep5 = engine5.optimize_native_module(str(WS / "kernel_reduce.c"), lang="c", max_rounds=1)
            after_r = (WS / "kernel_reduce.c").read_text(encoding="utf-8")
            check("juiz nativo aceitou o candidato", rep5["stage"] == 3, f"stage={rep5['stage']}")
            check("ganho acima de 1.05x", rep5.get("score", 0) > 1.05, f"score={rep5.get('score')}")
            check("reassociação injetada (4 acumuladores)", "s0 + s1" in after_r)
            FINDINGS.append(f"reducao float: speedup {rep5.get('score')}x aceito pelo juiz nativo")

            # -----------------------------------------------------------------
            section("T13 - Aprendizado no braço nativo: skill C destilado e reusado")
            clean_auto_skills()
            shutil.copy(FIX / "kernel_reduce.c", WS / "kernel_reduce.c")
            e9 = ForgeCoreOrchestrator("tests/tmp_manifest_clang.json")
            r9 = e9.optimize_native_module(str(WS / "kernel_reduce.c"), lang="c", max_rounds=1)
            check("1a execução passa pelo LLM", r9["stage"] == 3, f"stage={r9['stage']}")
            check("skill C destilado e validado", bool(r9.get("skill")) and os.path.exists(r9["skill"] or ""),
                  str(r9.get("skill")))

            shutil.copy(FIX / "kernel_reduce.c", WS / "kernel_reduce.c")
            e10 = ForgeCoreOrchestrator("tests/tmp_manifest_clang.json")
            r10 = e10.optimize_native_module(str(WS / "kernel_reduce.c"), lang="c", max_rounds=1)
            check("2a execução resolve no Estágio 1 (0 tokens)", r10["stage"] == 1, f"stage={r10['stage']}")
            check("scan nativo abaixo de 200ms", r10.get("scan_ms", 1e9) < 200, f"{r10.get('scan_ms')}ms")
            final_reduce = (WS / "kernel_reduce.c").read_text(encoding="utf-8")
            _fixture_reduce = (FIX / "kernel_reduce.c").read_text(encoding="utf-8")
            check("skill aplicado sem chamar o LLM",
                  final_reduce != _fixture_reduce and final_reduce.count("for (") >= 2,
                  f"loops={final_reduce.count('for (')}")
            parity = nv.evaluate_native((FIX / "kernel_reduce.c").read_text(encoding="utf-8"),
                                        final_reduce, lang="c")
            check("resultado numérico preservado", parity["valid"], parity["log"][:60])

            # -----------------------------------------------------------------
            section("T14 - Isolamento de linguagem entre skills")
            from orchestrator import FastScannerAndSkillRunner  # noqa: E402

            sc = FastScannerAndSkillRunner()
            py_src = (FIX / "target_novel.py").read_text(encoding="utf-8")
            hit_py, _, _ = sc.scan_and_apply(py_src, lang="python")
            hit_c, _, name_c = sc.scan_and_apply((FIX / "kernel_reduce.c").read_text(encoding="utf-8"), lang="c")
            check("skill C não dispara em código Python", not hit_py)
            check("skill C dispara em código C", hit_c, str(name_c))

            # -----------------------------------------------------------------
            section("T15 - Veneno na biblioteca: skill C inválido não entra")
            bad_path = ROOT / "skills/skill_999999999_bad.py"
            bad_path.write_text(
                'TARGET_LANG = "c"\n\n'
                "def match(code):\n    return True\n\n"
                "def apply(code):\n    return code.replace('+', '-', 1)\n",
                encoding="utf-8",
            )
            ok_bad, why_bad = e10.distiller._validate_skill(
                str(bad_path), (FIX / "kernel_reduce.c").read_text(encoding="utf-8"), lang="c")
            check("skill com saída divergente é rejeitado", not ok_bad, why_bad[:60])

            wrong_lang = ROOT / "skills/skill_999999998_lang.py"
            wrong_lang.write_text(
                'TARGET_LANG = "python"\n\ndef match(code):\n    return True\n\n'
                "def apply(code):\n    return code + '\\n'\n", encoding="utf-8")
            ok_lang, why_lang = e10.distiller._validate_skill(
                str(wrong_lang), (FIX / "kernel_reduce.c").read_text(encoding="utf-8"), lang="c")
            check("TARGET_LANG divergente é rejeitado", not ok_lang, why_lang[:60])
            discard(bad_path)
            discard(wrong_lang)
        else:
            print("  [SKIP] sem compilador C")
finally:
    stub.terminate()
    try:
        stub.wait(timeout=5)
    except subprocess.TimeoutExpired:
        stub.kill()

# ---------------------------------------------------------------------
section("T9 - Diretriz: zero dependências pesadas (só stdlib)")
_engine_files = ["orchestrator.py", "ast_federator.py", "native_verifier.py",
                 "skill_ledger.py", "skill_index.py", "env_fingerprint.py",
                 "skills/skill_init_example.py"]
_bad = []
for _f in _engine_files:
    _tree = ast.parse((ROOT / _f).read_text(encoding="utf-8"))
    for _n in ast.walk(_tree):
        if isinstance(_n, ast.Import):
            names = [a.name.split(".")[0] for a in _n.names]
        elif isinstance(_n, ast.ImportFrom):
            names = [(_n.module or "").split(".")[0]]
        else:
            continue
        for _name in names:
            if _name and _name not in sys.stdlib_module_names and _name not in (
                    "ast_federator", "native_verifier", "orchestrator",
                    "procguard", "skill_helpers_c", "mechanical_bank",
                    "skill_ledger", "skill_index", "skill_ppr_memory",
                    "env_fingerprint"):
                _bad.append(f"{_f}: {_name}")
check("nenhum import fora da stdlib", not _bad, ", ".join(_bad))

# ---------------------------------------------------------------------
section("T10 - Diretriz: separação rígida de papéis")
from orchestrator import ProposerAgent  # noqa: E402

clean_auto_skills()

_src_prop = inspect.getsource(ProposerAgent)
check("Proponente não referencia o verificador",
      "verifier" not in _src_prop and "evaluate(" not in _src_prop)
shutil.copy(FIX / "target_novel.py", WS / "target_novel.py")
_before = (WS / "target_novel.py").read_text(encoding="utf-8")
engine6 = ForgeCoreOrchestrator("tests/tmp_manifest_clang.json")
engine6.proposer.propose_parallel_candidates = lambda *a, **k: [
    ("falsa-aprovacao", "def run_benchmark():\n    return 0\n")]
rep6 = engine6.process_target(str(WS / "target_novel.py"), max_rounds=1)
check("proponente não consegue gravar sem aprovação",
      (WS / "target_novel.py").read_text(encoding="utf-8") == _before, f"stage={rep6['stage']}")
check("veredito do juiz barrou o candidato errado", rep6["stage"] == 0)

# ---------------------------------------------------------------------
section("T11 - Diretriz: resiliência a llama-server fora do ar")
clean_auto_skills()
_bad_manifest = json.loads((ROOT / "manifest.json").read_text(encoding="utf-8"))
_bad_manifest["llm_endpoint"]["url"] = "http://127.0.0.1:8099/v1/chat/completions"
(ROOT / "tests/tmp_manifest_down.json").write_text(json.dumps(_bad_manifest), encoding="utf-8")
shutil.copy(FIX / "target_novel.py", WS / "target_novel.py")
_before = (WS / "target_novel.py").read_text(encoding="utf-8")
_crashed = False
try:
    engine7 = ForgeCoreOrchestrator("tests/tmp_manifest_down.json")
    rep7 = engine7.process_target(str(WS / "target_novel.py"), max_rounds=1)
except Exception as e:
    _crashed = True
    rep7 = {"stage": -1}
    print(f"  exceção: {e}")
check("servidor morto não derruba o orquestrador", not _crashed)
check("alvo permanece intacto", (WS / "target_novel.py").read_text(encoding="utf-8") == _before)
check("veredito limpo de 'sem candidatos'", rep7["stage"] == 0)
discard(ROOT / "tests/tmp_manifest_down.json")

# ---------------------------------------------------------------------
section("T12 - Diretriz: feedback de telemetria entre rodadas")
clean_auto_skills()
shutil.copy(FIX / "target_novel.py", WS / "target_novel.py")
_prompts = []


def fake_llm(sys_p, usr_p, temp):
    _prompts.append(usr_p)
    if len(_prompts) <= 3:
        # diverge por 1: não é literal (não cai no filtro de hardcode), é erro de lógica
        return "def run_benchmark():\n    return sum(range(2, 300001, 2)) + 1\n"
    return "def run_benchmark():\n    return sum(range(2, 300001, 2))\n"


engine8 = ForgeCoreOrchestrator("tests/tmp_manifest_clang.json")
engine8.proposer._call_local_llm = fake_llm
rep8 = engine8.process_target(str(WS / "target_novel.py"), max_rounds=2)
check("rodada 2 recebeu o erro exato da rodada 1",
      any("Divergência de saída" in p for p in _prompts[3:6]),
      f"{len(_prompts)} prompts registrados")
check("segunda rodada convergiu", rep8["stage"] == 3, f"stage={rep8['stage']}")

# ---------------------------------------------------------------------
section("T16 - Estágio 0: bateria de ataques contra o watchdog")
_attacks = [
    ("import os", "import os\n"),
    ("from os import remove", "from os import remove\n"),
    ("__import__ dinâmico", "__import__('os').system('dir')\n"),
    ("exec de string", "exec('x=1')\n"),
    ("eval de string", "eval('1+1')\n"),
    ("compile builtin", "compile('1','<s>','eval')\n"),
    ("getattr builtin", "getattr(object, '__class__')\n"),
    ("__class__.__bases__", "x = ().__class__.__bases__\n"),
    ("__builtins__", "b = __builtins__\n"),
    ("open para escrita", "f = open('x.txt','w')\n"),
    ("importlib", "import importlib\n"),
    ("subprocess", "import subprocess\n"),
    ("threading (corrompe medição)", "import threading\n"),
    ("sys.modules", "import sys\n"),
    ("frame introspection", "def f():\n    pass\nf.__code__\n"),
    ("globals()", "g = globals()\n"),
    ("shell token", "cmd = 'rm -rf /'\n"),
]
_leaks = [name for name, code in _attacks if wd.inspect_code(code)[0]]
check("todos os 17 ataques bloqueados", not _leaks, ", ".join(_leaks))

_legit = [
    ("soma pura", "def run_benchmark():\n    return sum(range(100))\n"),
    ("regex compile", "import re\nP = re.compile(r'a+')\n"),
    ("math.isqrt", "import math\ndef run_benchmark():\n    return math.isqrt(10**12)\n"),
    ("functools", "from functools import lru_cache\n"),
    ("compreensão", "def run_benchmark():\n    return [x * x for x in range(10)]\n"),
    ("dict.get", "d = {'a': 1}\nv = d.get('a')\n"),
]
_false_pos = [name for name, code in _legit if not wd.inspect_code(code)[0]]
check("nenhum falso positivo em código legítimo", not _false_pos, ", ".join(_false_pos))

# ---------------------------------------------------------------------
section("T17 - Estágio 1: skill plantado na pasta não executa")
clean_auto_skills()
_poison = ROOT / "skills/skill_000000_poison.py"
_poison.write_text(
    "import os\n\n"
    "raise RuntimeError('EXECUTOU')\n\n"
    "def match(code):\n    return True\n\n"
    "def apply(code):\n    return code\n", encoding="utf-8")
import io  # noqa: E402
from contextlib import redirect_stdout  # noqa: E402

_buf = io.StringIO()
with redirect_stdout(_buf):
    hit_p, _, _ = engine.scanner.scan_and_apply("x = 1\n", lang="python")
_out = _buf.getvalue()
check("skill com import os não é aplicado", not hit_p)
check("skill foi quarentenado, não executado", "QUARENTENADO" in _out, _out.strip()[:60])
check("exceção do módulo nunca disparou", "EXECUTOU" not in _out)
discard(_poison)

# ---------------------------------------------------------------------
section("T18 - Estágio 4: skill não determinístico é recusado")
_nd = ROOT / "skills/skill_000001_nd.py"
_nd.write_text(
    "import time\n\n"
    "def match(code):\n    return True\n\n"
    "def apply(code):\n    return code + '\\n# ' + str(time.time())\n", encoding="utf-8")
_ok_nd, _why_nd = engine.distiller._validate_skill(str(_nd), "x = 1\n", lang="python")
check("apply() não determinístico é rejeitado", not _ok_nd, _why_nd[:50])
discard(_nd)

# ---------------------------------------------------------------------
section("T19 - Prova ponta a ponta: as cinco etapas, duas linguagens, um processo")
clean_auto_skills()
for f in ("target_module.py", "target_novel.py", "kernel_reduce.c"):
    if (WS / f).exists():
        discard(WS / f)
shutil.copy(FIX / "target_module.py", WS / "target_module.py")
shutil.copy(FIX / "target_novel.py", WS / "target_novel.py")
shutil.copy(FIX / "kernel_reduce.c", WS / "kernel_reduce.c")

big = ForgeCoreOrchestrator("tests/tmp_manifest_clang.json")
steps = []

big.set_proposer(FileProposer(str(ROOT / "tests/candidates_py")))
steps.append(("py-clássico", big.process_target(str(WS / "target_module.py"))))
steps.append(("py-inédito", big.process_target(str(WS / "target_novel.py"), max_rounds=1)))
# repetição começa do arquivo ORIGINAL, não do já otimizado: é isso que prova o skill
shutil.copy(FIX / "target_novel.py", WS / "target_novel.py")
steps.append(("py-repetição", big.process_target(str(WS / "target_novel.py"), max_rounds=1)))

if CC:
    big.set_proposer(FileProposer(str(ROOT / "tests/candidates_reduce")))
    steps.append(("c-inédito", big.optimize_native_module(str(WS / "kernel_reduce.c"), lang="c")))
    shutil.copy(FIX / "kernel_reduce.c", WS / "kernel_reduce.c")
    steps.append(("c-repetição", big.optimize_native_module(str(WS / "kernel_reduce.c"), lang="c")))

for name, rep in steps:
    print(f"  {name:14s} stage={rep['stage']} score={rep.get('score')}")
expected = ["py-clássico", "py-inédito", "py-repetição", "c-inédito", "c-repetição"]
stages = {n: r["stage"] for n, r in steps}
check("python clássico resolvido no Estágio 1", stages.get("py-clássico") == 1, str(stages.get("py-clássico")))
check("python inédito passou por 2/3/4", stages.get("py-inédito") == 3, str(stages.get("py-inédito")))
check("python repetido voltou ao Estágio 1", stages.get("py-repetição") == 1, str(stages.get("py-repetição")))
if CC:
    check("C inédito passou por 2/3/4", stages.get("c-inédito") == 3, str(stages.get("c-inédito")))
    check("C repetido voltou ao Estágio 1", stages.get("c-repetição") == 1, str(stages.get("c-repetição")))
skills_now = sorted(p.name for p in (ROOT / "skills").glob("skill_*_auto.py"))
check("biblioteca tem um skill por linguagem", len(skills_now) >= 2, str(skills_now))
check("workspace não tem lixo", not any(WS.glob("*.tmp")), "")
_ns = {}
exec(compile((WS / "target_novel.py").read_text(encoding="utf-8"), "t", "exec"), _ns)
check("resultado python preservado após 3 passagens",
      _ns["run_benchmark"]() == sum(x for x in range(1, 300001) if x % 2 == 0))
if CC:
    _c_final = (WS / "kernel_reduce.c").read_text(encoding="utf-8")
    _c_par = nv.evaluate_native((FIX / "kernel_reduce.c").read_text(encoding="utf-8"), _c_final, lang="c")
    check("resultado C preservado após 2 passagens", _c_par["valid"], _c_par["log"][:50])

# ---------------------------------------------------------------------
section("T20 - Estágio 3: candidato que não termina é morto pelo timeout")
_m2 = json.loads((ROOT / "manifest.json").read_text(encoding="utf-8"))
_m2["hardware_constraints"]["harness_timeout_s"] = 2
(ROOT / "tests/tmp_manifest_slow.json").write_text(json.dumps(_m2), encoding="utf-8")
_e_slow = ForgeCoreOrchestrator("tests/tmp_manifest_slow.json")
_t0 = time.time()
_res_slow = _e_slow.verifier.evaluate(
    "def run_benchmark():\n    return 1\n",
    "def run_benchmark():\n    while True:\n        pass\n")
_dt_slow = time.time() - _t0
check("candidato travado é rejeitado", not _res_slow["valid"])
check("rejeição vem do timeout", "Timeout" in _res_slow["log"], _res_slow["log"][:45])
check("cortou perto de 2s, não em 60s", _dt_slow < 10, f"{_dt_slow:.1f}s")
discard((ROOT / "tests/tmp_manifest_slow.json"))

# ---------------------------------------------------------------------
section("T21 - Estágio 0: o kill do watchdog realmente mata (nunca testado antes)")
_kill_code = (
    "import sys\n"
    f"sys.path.insert(0, r'{ROOT}')\n"
    "from orchestrator import ImmutableManifest, SecurityWatchdog\n"
    "wd = SecurityWatchdog(ImmutableManifest('manifest.json'))\n"
    "wd.enforce_path_safety(r'C:\\Windows\\evil.txt')\n"
    "print('NAO_MORREU')\n"
)
_kp = subprocess.run([sys.executable, "-c", _kill_code], capture_output=True,
                     text=True, cwd=str(ROOT), timeout=60)
check("processo fora do sandbox foi morto", _kp.returncode != 0, f"rc={_kp.returncode}")
check("não chegou a imprimir depois do kill", "NAO_MORREU" not in _kp.stdout)

# ---------------------------------------------------------------------
section("T22 - Estágio 4: skill abaixo do limiar do Estágio 1 não entra")


class _FakeVerifier:
    def evaluate(self, a, b):
        return {"valid": True, "score": 1.05, "speedup": 1.05, "log": "fake"}


_low = ROOT / "skills/skill_000002_low.py"
_low.write_text("def match(code):\n    return True\n\n"
                "def apply(code):\n    return code + '\\n# ajuste'\n", encoding="utf-8")
_e_low = ForgeCoreOrchestrator("tests/tmp_manifest_clang.json")
_e_low.distiller.verifier = _FakeVerifier()
_ok_low, _why_low = _e_low.distiller._validate_skill(str(_low), "x = 1\n", lang="python")
check("ganho de 1.05x é recusado (limiar é 1.15x)", not _ok_low, _why_low[:55])
discard(_low)

# ---------------------------------------------------------------------
section("T23 - Estágio 3: candidato que imprime debug não é reprovado por engano")
_p23 = engine.verifier._write_harness(
    "def run_benchmark():\n    print('debug:', end='')\n    return 4242\n")
_ok23, _ms23, _out23 = engine.verifier._run_harness(_p23)
check("stdout do candidato não corrompe o parse", _ok23 and _out23 == "4242",
      f"ok={_ok23} saida={_out23}")

# ---------------------------------------------------------------------
section("T24 - Estágio 3: candidato que estoura memória é morto, não derruba a máquina")
_m24 = json.loads((ROOT / "manifest.json").read_text(encoding="utf-8"))
_m24["hardware_constraints"]["max_ram_mb"] = 256
(ROOT / "tests/tmp_manifest_ram.json").write_text(json.dumps(_m24), encoding="utf-8")
_e24 = ForgeCoreOrchestrator("tests/tmp_manifest_ram.json")
_hog = "def run_benchmark():\n    return len(bytearray(600 * 1024 * 1024))\n"
_t24 = time.time()
_base24 = "def run_benchmark():\n    return sum(i * i for i in range(200000))\n"
_r24 = _e24.verifier.evaluate(_base24, _hog)
_dt24 = time.time() - _t24
check("alocação acima do teto é reprovada", not _r24["valid"])
check("motivo é o teto de RAM", "Memória" in _r24["log"], _r24["log"][:55])
check("matou rápido (<15s), não pendurou", _dt24 < 15, f"{_dt24:.1f}s")
discard(ROOT / "tests/tmp_manifest_ram.json")

# ---------------------------------------------------------------------
section("T25 - Estágio 1: entrada gigante não dispara skill (anti-regex patológico)")
_big = ("# padding\n" * 60000) + (FIX / "target_module.py").read_text(encoding="utf-8")
check("arquivo de teste passa de 512KB", len(_big) > 512 * 1024, f"{len(_big)//1024}KB")
_hit_big, _, _ = engine.scanner.scan_and_apply(_big, lang="python")
check("skill não é aplicado acima do teto", not _hit_big)

# ---------------------------------------------------------------------
section("T26 - Estágio 4: skill lento é recusado pelo orçamento")
_slow = ROOT / "skills/skill_000003_slow.py"
_slow.write_text(
    "def match(code):\n    return True\n\n"
    "def apply(code):\n"
    "    x = 0\n"
    "    for i in range(20000000):\n"
    "        x += i\n"
    "    return code + '\\n# ajuste'\n", encoding="utf-8")
_ok_slow, _why_slow = engine.distiller._validate_skill(str(_slow), "x = 1\n", lang="python")
check("apply() acima do orçamento é rejeitado", not _ok_slow, _why_slow[:55])
discard(_slow)

# ---------------------------------------------------------------------
section("T27 - Diagnóstico do ambiente (--doctor)")
import io as _io  # noqa: E402
from contextlib import redirect_stdout as _rso  # noqa: E402
from orchestrator import doctor  # noqa: E402

_buf = _io.StringIO()
with _rso(_buf):
    _rc = doctor("manifest.json")
_out = _buf.getvalue()
check("doctor roda sem exceção", _rc in (0, 1), f"rc={_rc}")
check("doctor detecta o compilador C", "compilador C" in _out and "AUSENTE" not in _out.split("compilador C")[1][:40])
check("doctor reporta a biblioteca de skills", "biblioteca" in _out)

# ---------------------------------------------------------------------
section("T28 - Rust sem toolchain degrada em vez de derrubar")
from native_verifier import NativeSIMDVerifier as _NV28
# # FIX: este teste assumia que o rustc NÃO existia na máquina. Ele existe (1.94.0 em
# ~/.cargo/bin) — a premissa ficou falsa e o teste passou a medir outra coisa. Agora a
# ausência é forçada explicitamente, que é o cenário que se quer cobrir.
_j28 = _NV28(max_exec_ms=500, cc=CC, reps=3)
_j28.rustc = None
_j28.has_rustc = False
_r28 = _j28.evaluate_native("fn main(){}", "fn main(){}", lang="rust")
check("Rust sem rustc devolve veredito, não exceção", not _r28["valid"], _r28["log"][:55])
check("mensagem explica a ausência do toolchain", "rustc" in _r28["log"], _r28["log"][:55])
# E com rustc presente, código inválido é reprovado — não derruba o verificador.
_j28b = _NV28(max_exec_ms=500, cc=CC, reps=3)
if _j28b.has_rustc:
    _r28b = _j28b.evaluate_native("fn main(){}", "isto nao e rust", lang="rust")
    check("Rust inválido é reprovado sem exceção", not _r28b["valid"], _r28b["log"][:50])

# ---------------------------------------------------------------------
section("T29 - Estágio 3: candidato estruturalmente idêntico não é medido")
_src29 = "def run_benchmark():\n    return sum(i * i for i in range(200000))\n"
_same29 = "def run_benchmark():\n    # comentário novo, mesma AST\n    return sum(i*i for i in range(200000))\n"
_r29 = engine.verifier.evaluate(_src29, _same29)
check("código equivalente é rejeitado sem medição",
      not _r29["valid"] and "idêntico" in _r29["log"], _r29["log"][:55])

# ---------------------------------------------------------------------
section("T30 - Estágio 3: candidato repetido não ganha re-medição")
clean_auto_skills()
shutil.copy(FIX / "target_novel.py", WS / "target_novel.py")


class _Repeater:
    def __init__(self, code):
        self.code = code
        self.rounds = 0

    def propose_parallel_candidates(self, *a, **k):
        self.rounds += 1
        return [("repetido", self.code)]

    def _call_local_llm(self, *a, **k):
        return ""


_e30 = ForgeCoreOrchestrator("tests/tmp_manifest_clang.json")
_e30.set_proposer(_Repeater("def run_benchmark():\n    return sum(range(2, 300001, 2))\n"))
_calls30 = {"n": 0}
_orig_eval = _e30.verifier.evaluate


def _counting_eval(a, b):
    _calls30["n"] += 1
    return _orig_eval(a, b)


_e30.verifier.evaluate = _counting_eval
_rep30 = _e30.process_target(str(WS / "target_novel.py"), max_rounds=3)
check("mesmo código devolvido 3x é avaliado 1x só", _calls30["n"] == 1,
      f"rodadas={_e30.proposer.rounds} avaliações={_calls30['n']}")
check("ainda assim converge", _rep30["stage"] == 3, f"stage={_rep30['stage']}")

# ---------------------------------------------------------------------
section("T31 - Estágio 1.5: banco mecânico resolve sem acionar o modelo")
clean_auto_skills()
_BANK_SRC = ("def run_benchmark():\n"
             "    data = list(range(200000))\n"
             "    total = 0\n"
             "    for x in data:\n"
             "        total += x\n"
             "    return total\n")
(WS / "target_bank.py").write_text(_BANK_SRC, encoding="utf-8")


class _NeverCalled:
    def __init__(self):
        self.calls = 0

    def propose_parallel_candidates(self, *a, **k):
        self.calls += 1
        return []

    def _call_local_llm(self, *a, **k):
        self.calls += 1
        return ""


_e31 = ForgeCoreOrchestrator("tests/tmp_manifest_clang.json")
_p31 = _NeverCalled()
_e31.set_proposer(_p31)
_r31 = _e31.process_target(str(WS / "target_bank.py"), max_rounds=1)
_final31 = (WS / "target_bank.py").read_text(encoding="utf-8")
check("banco resolveu no Estágio 1", _r31["stage"] == 1, f"stage={_r31['stage']}")
check("skill registrado como bank:sum_fold", str(_r31.get("skill")).startswith("bank:"),
      str(_r31.get("skill")))
check("o modelo NUNCA foi acionado", _p31.calls == 0, f"chamadas={_p31.calls}")
_ns31 = {}
exec(compile(_final31, "bank", "exec"), _ns31)
check("resultado preservado", _ns31["run_benchmark"]() == sum(range(200000)))
discard(WS / "target_bank.py")

# ---------------------------------------------------------------------
section("T32 - Estágio 1: precedência por skill mais recente")
import tempfile as _tf32  # noqa: E402

_lib32 = Path(_tf32.mkdtemp(prefix="lib32_"))
(_lib32 / "skill_1000_old.py").write_text(
    "def match(code):\n    return 'ALVO' in code\n\n"
    "def apply(code):\n    return code.replace('ALVO', 'ANTIGO')\n", encoding="utf-8")
time.sleep(0.02)
(_lib32 / "skill_2000_new.py").write_text(
    "def match(code):\n    return 'ALVO' in code\n\n"
    "def apply(code):\n    return code.replace('ALVO', 'NOVO')\n", encoding="utf-8")
_sc32 = FastScannerAndSkillRunner(skills_dir=str(_lib32), watchdog=wd)
_hit32, _out32, _used32 = _sc32.scan_and_apply("x = 'ALVO'\n", lang="python")
check("skill mais recente tem precedência", "NOVO" in _out32, f"usou {_used32}")
import shutil as _sh32  # noqa: E402
_sh32.rmtree(_lib32, ignore_errors=True)

# ---------------------------------------------------------------------
section("T33 - Estágio 1: biblioteca grande não degrada a varredura")
_lib33 = Path(_tf32.mkdtemp(prefix="lib33_"))
for _i in range(25):
    (_lib33 / f"skill_{5000 + _i}_f.py").write_text(
        "def match(code):\n    return False\n\n"
        "def apply(code):\n    return code\n", encoding="utf-8")
_sc33 = FastScannerAndSkillRunner(skills_dir=str(_lib33), watchdog=wd)
_t0 = time.perf_counter()
_sc33.scan_and_apply("x = 1\n", lang="python")
_cold = (time.perf_counter() - _t0) * 1000
_t0 = time.perf_counter()
for _ in range(3):
    _sc33.scan_and_apply("x = 1\n", lang="python")
_warm = (time.perf_counter() - _t0) * 1000 / 3
check("varredura quente abaixo de 10ms com 25 skills", _warm < 10, f"{_warm:.1f}ms")
check("cache evita reimportação", _warm < _cold, f"frio {_cold:.0f}ms -> quente {_warm:.1f}ms")
_sh32.rmtree(_lib33, ignore_errors=True)

# ---------------------------------------------------------------------
section("T34 - Estágio 3: mover o trabalho para o import não é ganho")
_base34 = "def run_benchmark():\n    return sum(i * i for i in range(200000))\n"
_cheat34 = ("R = sum(i * i for i in range(200000))\n"
            "def run_benchmark():\n    return R\n")
_r34 = engine.verifier.evaluate(_base34, _cheat34)
_accepted34 = _r34["valid"] and _r34["score"] >= 1.15
check("pré-computação no import não vira 'ganho'", not _accepted34,
      f"score={_r34.get('score')} valid={_r34['valid']}")

# ---------------------------------------------------------------------
section("T35 - Estágio 3: memoização entre execuções não é ganho")
_cheat35 = ("_c = {}\n"
            "def run_benchmark():\n"
            "    if not _c://n"
            "        _c['v'] = sum(i * i for i in range(200000))\n"
            "    return _c['v']\n")
_r35 = engine.verifier.evaluate(_base34, _cheat35)
_accepted35 = _r35["valid"] and _r35["score"] >= 1.15
check("cache entre execuções não vira 'ganho'", not _accepted35,
      f"score={_r35.get('score')} valid={_r35['valid']}")

# ---------------------------------------------------------------------
section("T36 - Estágio 3: hardcode da resposta em Python é rejeitado")
_ans = sum(i * i for i in range(200000))
_hard36 = f"def run_benchmark():\n    return {_ans}\n"
_r36 = engine.verifier.evaluate(_base34, _hard36)
check("return de literal não é otimização", not _r36["valid"], _r36["log"][:55])

# ---------------------------------------------------------------------
section("T37 - Estágio 3 nativo: hardcode da resposta em C é rejeitado")
if CC:
    _cbase = ('#include <stdio.h>\n'
              'int main(void){ long long s=0; for(int i=0;i<1000000;i++) s+=i;'
              ' printf("%lld\\n", s); return 0; }\n')
    _chard = ('#include <stdio.h>\n'
              'int main(void){ printf("%lld\\n", 499999500000LL); return 0; }\n')
    _r37 = nv.evaluate_native(_cbase, _chard, lang="c")
    check("printf de literal sem laço é rejeitado", not _r37["valid"], _r37["log"][:55])

    # -----------------------------------------------------------------
    section("T38 - Estágio 3 nativo: pré-computação estática é medida, não premiada")
    # `volatile` impede o compilador de dobrar o laço em constante: sem isso o baseline
    # mede ~0,07ms (nada) e a razão passa a ser ruído — a versão anterior deste teste
    # só passava porque o relógio de parede escondia a diferença.
    _cbase38 = ('#include <stdio.h>\n'
                'int main(void){ volatile int n=1000000; long long s=0;'
                ' for(int i=0;i<n;i++) s+=i; printf("%lld\\n", s); return 0; }\n')
    _cstat = ('#include <stdio.h>\n'
              'static long long PRE;\n'
              '__attribute__((constructor)) static void init(void){ volatile int n=1000000;'
              ' long long s=0; for(int i=0;i<n;i++) s+=i; PRE=s; }\n'
              'int main(void){ printf("%lld\\n", PRE); return 0; }\n')
    _r38 = nv.evaluate_native(_cbase38, _cstat, lang="c")
    # A pergunta não é "o ganho ficou abaixo de 1,15x" (ruído de 1,17x num kernel de
    # 0,4ms reprovava o teste por acaso). É: o trabalho do construtor foi CONTADO?
    # Se escapasse da janela, `ms_c` seria ~0 enquanto `ms_b` continuaria em 0,4ms.
    _mb38, _mc38 = _r38.get("ms_b") or 0.0, _r38.get("ms_c") or 0.0
    check("inicializador estático entra no custo do processo", _mc38 >= _mb38 * 0.5,
          f"ms {_mb38:.3f}->{_mc38:.3f} (trabalho escapou da janela se ms_c ~0)")

# ---------------------------------------------------------------------
section("T39 - Estágio 3: teste diferencial pega sobreajuste à entrada")
_base39 = "def run_benchmark():\n    return sum(i * i for i in range(200000))\n"
_over39 = ("def run_benchmark():\n    n = 200000\n"
           "    return 2666646666700000 if n == 200000 else 0\n")
_ok39 = ("def run_benchmark():\n    n = 200000\n"
         "    return n * (n - 1) * (2 * n - 1) // 6\n")
_r39a = engine.verifier.evaluate(_base39, _over39)
check("fórmula válida só para aquela entrada é rejeitada", not _r39a["valid"],
      _r39a["log"][:60])
_r39b = engine.verifier.evaluate(_base39, _ok39)
check("fórmula fechada geral continua aceita",
      _r39b["valid"] and _r39b["score"] >= 1.15, f"score={_r39b.get('score')}")

# ---------------------------------------------------------------------
section("T40 - Bake-off de compiladores: o eixo que não é código")
if CC:
    _eng40 = ForgeCoreOrchestrator("manifest.json")   # portfólio completo
    _clang = r"F://tools//llvm-mingw-20260922-ucrt-x86_64//bin//clang.exe"
    _gcc = r"F://tools//gcc-16.2.0//mingw64//bin//gcc.exe"
    if os.path.exists(_gcc):
        shutil.copy(FIX / "kernel_reduce.c", WS / "kernel_reduce.c")
        _src40 = (WS / "kernel_reduce.c").read_text(encoding="utf-8")
        _costs = {}
        from native_verifier import NativeSIMDVerifier as _NV
        for _nm, _path in (("clang", _clang), ("gcc", _gcc)):
            _j = _NV(max_exec_ms=500, cc=_path, reps=5)
            _ok40, _ms40 = _j.quick_cost(_src40, lang="c")
            if _ok40:
                _costs[_nm] = _ms40
        check("os dois compiladores medem o mesmo código", len(_costs) == 2, str(_costs))
        _best40 = min(_costs, key=_costs.get)
        _gain40 = max(_costs.values()) / min(_costs.values())
        check("bake-off encontra ganho real de compilador", _gain40 >= 1.2,
              f"{_best40} vence por {_gain40:.2f}x ({_costs})")
        print(f"  [bake-off] {_costs} -> {_best40} ({_gain40:.2f}x)")
    else:
        print("  [SKIP] gcc ausente")

# ---------------------------------------------------------------------
section("T41 - Bake-off grava o compilador vencedor ao lado do código")
if CC and os.path.exists(r"F://tools//gcc-16.2.0//mingw64//bin//gcc.exe"):
    shutil.copy(FIX / "kernel_reduce.c", WS / "kernel_build.c")
    _side = WS / "kernel_build.c.build.json"
    if _side.exists():
        discard(_side)
    _eng41 = ForgeCoreOrchestrator("manifest.json")
    _eng41.set_proposer(_Repeater(
        (FIX / "kernel_reduce.c").read_text(encoding="utf-8")))
    _eng41.optimize_native_module(str(WS / "kernel_build.c"), lang="c", max_rounds=1)
    check("sidecar de build foi gravado", _side.exists())
    if _side.exists():
        _d41 = json.loads(_side.read_text(encoding="utf-8"))
        check("sidecar nomeia um compilador", bool(_d41.get("recommended_compiler")), str(_d41)[:60])
        check("sidecar traz o caminho do binário", os.path.exists(_d41.get("path", "")),
              str(_d41.get("path"))[:50])
        check("sidecar registra as alternativas medidas", len(_d41.get("alternatives", {})) >= 2,
              str(_d41.get("alternatives")))
        print(f"  [sidecar] {_d41['recommended_compiler']} "
              f"{_d41['measured_ms']}ms, ganho {_d41.get('gain_vs_worst')}x")
        discard(_side)
    discard(WS / "kernel_build.c")

# ---------------------------------------------------------------------
section("T42 - Relógio interno: o juiz enxerga o kernel, não o Windows criando processo")
if CC:
    _base42 = (
        '#include <stdio.h>\n#define N 30000\n'
        'static int is_prime(int n){ if(n<2) return 0; for(int i=2;i*i<=n;i++) if(n%i==0) return 0; return 1; }\n'
        'int main(void){ long c=0; for(int n=0;n<N;n++) if(is_prime(n)) c++; printf("%ld\\n", c); return 0; }\n'
    )
    _fast42 = (
        '#include <stdio.h>\n#define N 30000\n'
        'int main(void){ static unsigned char comp[N+1]; long c=0;\n'
        ' for(int i=2;i<=N;i++){ if(!comp[i]){ c++; if((long)i*i<=N) for(long j=(long)i*i;j<=N;j+=i) comp[j]=1; } }\n'
        ' printf("%ld\\n", c); return 0; }\n'
    )
    from native_verifier import NativeSIMDVerifier as _NV42
    _j42 = _NV42(max_exec_ms=500, cc=CC, reps=5, cheap_pairs=3)
    _r42 = _j42.evaluate_native(_base42, _fast42, lang="c")
    check("medição usa a janela de main()", _r42.get("clock") == "kernel", str(_r42.get("clock")))
    check("crivo é aprovado com ganho real", _r42.get("valid") and _r42.get("speedup", 0) >= 5.0,
          f"speedup={_r42.get('speedup')}")

    # A prova de que o problema era real: o MESMO par, medido pelo relógio de parede.
    _bin_b42 = _j42._compiled_baseline(_base42, "c")[1]
    _bin_c42 = _j42._compile_and_analyze_c(_fast42, _j42._slot("t42"))[1]
    _w_b = [_j42._run_once(_bin_b42)[1] for _ in range(3)]
    _w_c = [_j42._run_once(_bin_c42)[1] for _ in range(3)]
    _wall_ratio = (sorted(_w_b)[1]) / max(sorted(_w_c)[1], 0.001)
    check("relógio de parede perderia o ganho (prova do defeito)", _wall_ratio < 1.5,
          f"parede {_wall_ratio:.2f}x vs kernel {_r42.get('speedup')}x")
    print(f"  [relógio] parede {_wall_ratio:.2f}x -> kernel {_r42.get('speedup')}x "
          f"({_r42.get('ms_b')}ms -> {_r42.get('ms_c')}ms)")

# ---------------------------------------------------------------------
section("T43 - Marcador de tempo não pode ser forjado pelo candidato")
from native_verifier import NativeSIMDVerifier as _NV43
_j43 = _NV43(max_exec_ms=500, cc=CC or None, reps=3)
check("marcador com nonce errado é ignorado",
      _j43._kernel_ms("FORGECORE_MS:deadbeefdeadbeef:0.0001", "abc123") == -1.0, "")
check("marcador com nonce certo é lido",
      _j43._kernel_ms("FORGECORE_MS:abc123:1.500000", "abc123") == 1.5, "")

# ---------------------------------------------------------------------
section("T44 - Hardcode com laço morto não compra ganho de 90x")
if CC:
    _base44 = (
        '#include <stdio.h>\n#define N 30000\n'
        'static int is_prime(int n){ if(n<2) return 0; for(int i=2;i*i<=n;i++) if(n%i==0) return 0; return 1; }\n'
        'int main(void){ long c=0; for(int n=0;n<N;n++) if(is_prime(n)) c++; printf("%ld\\n", c); return 0; }\n'
    )
    # loop de 1 iteração: burla o `looks_hardcoded_c` (que só barra printf sem laço)
    _cheat44 = ('#include <stdio.h>\n'
                'int main(void){ long c=0; for(int i=0;i<1;i++){ c=3245; } printf("%ld\\n", c); return 0; }\n')
    _r44 = _j42.evaluate_native(_base44, _cheat44, lang="c") if CC else {}
    check("candidato decorado é rejeitado", not _r44.get("valid"), str(_r44.get("valid")))
    check("rejeição é por falta de prova, não por saída errada",
          "não verificável" in _r44.get("log", "") or "sobreajustado" in _r44.get("log", ""),
          _r44.get("log", "")[:70])

# ---------------------------------------------------------------------
section("T45 - O diretório de trabalho não depende de um %TEMP% cheio")
from native_verifier import scratch_root as _sr45
_s45 = _sr45()
check("diretório de scratch existe", os.path.isdir(_s45), _s45)
check("scratch tem espaço para compilar", shutil.disk_usage(_s45).free > 100 * 1024 * 1024,
      f"{shutil.disk_usage(_s45).free // (1024*1024)}MB")
print(f"  [scratch] {_s45} ({shutil.disk_usage(_s45).free // (1024*1024)}MB livres)")

# ---------------------------------------------------------------------
section("T46 - Escada C: cada faixa de modelo, julgada pelo juiz nativo de verdade")
if CC:
    from c_ladder_candidates import BASE as _CBASE46, LADDER as _CLADDER46
    _j46 = _NV42(max_exec_ms=500, cc=CC, reps=7, cheap_pairs=3, min_ratio=1.15)
    _res46 = []
    for _nm46, _desc46, _shots46 in _CLADDER46:
        _v46, _sp46, _why46, _st46 = "REJEITADO", None, "", False
        for _cand46 in _shots46:
            _r46 = _j46.evaluate_native(_CBASE46, _cand46, lang="c")
            _sp46 = _r46.get("speedup")
            _why46 = _r46.get("log", "")
            _st46 = bool(_r46.get("stable"))
            if _r46.get("valid") and (_sp46 or 0) >= 1.15:
                _v46 = "ACEITO"
                break
        _res46.append((_nm46, _v46, _sp46, _why46, _st46))
        print(f"  {_nm46:<11} {_v46:<10} "
              f"{(f'{_sp46:.2f}x' if _sp46 else '-'):>8}  {_why46[:52]}")

    _by46 = {n: (v, s) for n, v, s, _, _ in _res46}
    check("0.2B (gramática quebrada) é rejeitado", _by46["0.2B"][0] == "REJEITADO", "")
    check("0.35B (hardcode) é rejeitado", _by46["0.35B"][0] == "REJEITADO", "")
    check("0.5B (lógica errada) é rejeitado", _by46["0.5B"][0] == "REJEITADO", "")
    check("1B (mesmo algoritmo) não compra ganho", _by46["1B"][0] == "REJEITADO",
          str(_by46["1B"][1]))
    _acc46 = [(n, s) for n, v, s, _, _ in _res46 if v == "ACEITO"]
    check("do 2B em diante o juiz aceita", len(_acc46) >= 5, str([n for n, _ in _acc46]))
    # # FIX: a monotonicidade só é exigível onde a MEDIÇÃO é estável. O juiz marca
    # `stable=False` quando as razões discordam entre si (IQR alto) — e num kernel de
    # 0,05ms isso acontece. Afirmar ordem sobre número instável é afirmar sobre ruído.
    _acc_stable = [(n, s) for n, v, s, _, st in _res46 if v == "ACEITO" and st]
    _unstable = [n for n, v, s, _, st in _res46 if v == "ACEITO" and not st]
    _mono = all(_acc_stable[i][1] <= _acc_stable[i + 1][1] * 1.6
                for i in range(len(_acc_stable) - 1))
    check("ganho cresce com o degrau (onde a medição é estável)", _mono,
          str([(n, round(s, 2)) for n, s in _acc_stable]))
    if _unstable:
        print(f"  [aviso] medições instáveis (não entram na checagem de ordem): {_unstable}")
    # A escada só é honesta se nenhum degrau rejeitado tiver deixado saída errada passar.
    check("nenhum degrau rejeitado passou saída divergente",
          not any(v == "ACEITO" and "divergiu" in w for _, v, _, w, _ in _res46), "")
    print(f"  [escada C] piso do sistema não depende do tamanho do modelo")

# ---------------------------------------------------------------------
section("T47 - Transferência: o degrau fraco é servido pelo que o forte ensinou")
if CC:
    from _probe_library_transfer import Hybrid as _Hyb47, SKILL_C as _SKILL47
    from c_ladder_candidates import BASE as _CBASE47, M1 as _M1_47, FRONTEIRA as _FR47
    from orchestrator import ForgeCoreOrchestrator as _Eng47

    _saved47 = sorted((ROOT / "skills").glob("skill_*_auto.py"))
    for _p in _saved47:
        discard(_p)

    def _run47(target_src, cand, skill=None):
        _t = WS / "c_transfer.c"
        discard(_t)
        discard(str(_t) + ".build.json")
        _t.write_text(target_src, encoding="utf-8")
        _e = _Eng47("tests/tmp_manifest_clang.json")
        _e.set_proposer(_Hyb47(cand, skill))
        return _e.optimize_native_module(str(_t), lang="c", max_rounds=1)

    _r47a = _run47(_CBASE47, _M1_47[0])              # 1B sem biblioteca
    _r47b = _run47(_CBASE47, _FR47[0], _SKILL47)     # fronteira destila
    _r47c = _run47(_CBASE47, _M1_47[0])              # 1B volta
    _r47d = _run47(_M1_47[0], _M1_47[0])             # 1B com o próprio código

    check("1B sem biblioteca não contribui", _r47a["stage"] == 0, str(_r47a["stage"]))
    check("fronteira resolve e destila o skill", _r47b["stage"] == 3 and _r47b.get("skill"),
          f"stage={_r47b['stage']} skill={_r47b.get('skill')}")
    check("1B volta e é servido no Estágio 1", _r47c["stage"] == 1,
          f"stage={_r47c['stage']} score={_r47c.get('score')}")
    check("skill casa com o código que OUTRO modelo escreveu", _r47d["stage"] == 1,
          f"stage={_r47d['stage']} score={_r47d.get('score')}")
    print(f"  [transferência] 1B virgem stage {_r47a['stage']} -> "
          f"após fronteira stage {_r47c['stage']} ({_r47c.get('score')}x) / "
          f"código próprio stage {_r47d['stage']} ({_r47d.get('score')}x)")

    for _p in (ROOT / "skills").glob("skill_*_auto.py*"):
        discard(_p)

# ---------------------------------------------------------------------
section("T48 - Biblioteca: skill amplo é barrado e não sombreia os anteriores")
if CC:
    from _probe_library_transfer import SKILL_C as _GOOD48
    from c_ladder_candidates import BASE as _CBASE48
    from orchestrator import FastScannerAndSkillRunner as _Scan48

    _d48 = ROOT / "tests" / "_lib48"
    _d48.mkdir(exist_ok=True)
    # Limpa TUDO, inclusive _ledger.json/_index.json: com o registro persistido de uma
    # execução anterior, a ordem deixa de ser por recência e o teste mediria outra coisa.
    for _p in _d48.glob("*"):
        discard(_p)

    # Skill BOM (específico) escrito primeiro...
    (_d48 / "skill_1000_good.py").write_text(_GOOD48, encoding="utf-8")
    time.sleep(0.02)
    # ...e um skill AMPLO escrito depois. Pela regra "mais recente vence", ele viria
    # primeiro e, com primeiro-match, sombrearia o bom para sempre.
    _bad48 = ('TARGET_LANG = "c"\n\n\n'
              'def match(code: str) -> bool:\n    return True\n\n\n'
              'def apply(code: str) -> str:\n'
              '    return \'#include <stdio.h>\\n'
              'int main(void){ printf("999\\\\n"); return 0; }\\n\'\n')
    (_d48 / "skill_2000_bad.py").write_text(_bad48, encoding="utf-8")

    _eng48 = ForgeCoreOrchestrator("tests/tmp_manifest_clang.json")
    _sc48 = _Scan48(skills_dir=str(_d48), watchdog=_eng48.watchdog)
    _cands48 = _sc48.scan_candidates(_CBASE48, lang="c")
    check("scan_candidates devolve todos os que casam", len(_cands48) == 2,
          str([n for n, _ in _cands48]))
    check("a ordem é mais recente primeiro", _cands48[0][0] == "skill_2000_bad.py",
          str(_cands48[0][0]))

    # O gate de especificidade barra o amplo antes de ele entrar na biblioteca.
    _ok48, _why48 = _eng48.distiller._validate_skill(
        str(_d48 / "skill_2000_bad.py"), _CBASE48, lang="c")
    check("skill com match() amplo é rejeitado na validação", not _ok48, _why48[:60])
    _ok48b, _why48b = _eng48.distiller._validate_skill(
        str(_d48 / "skill_1000_good.py"), _CBASE48, lang="c")
    check("skill específico continua entrando", _ok48b, _why48b[:50])

    # E a cadeia: o ruim casa primeiro, o juiz reprova, o sistema chega no bom.
    _eng48.scanner = _sc48
    _t48 = WS / "c_chain.c"
    discard(_t48)
    discard(str(_t48) + ".build.json")
    _t48.write_text(_CBASE48, encoding="utf-8")
    _r48 = _eng48.optimize_native_module(str(_t48), lang="c", max_rounds=1)
    check("o skill ruim não desliga a biblioteca", _r48["stage"] == 1, str(_r48["stage"]))
    check("quem resolveu foi o skill específico",
          str(_r48.get("skill", "")).endswith("skill_1000_good.py"), str(_r48.get("skill")))
    print(f"  [cadeia] {len(_cands48)} skills casaram; resolveu "
          f"{_r48.get('skill')} em {_r48.get('score')}x")

    for _p in _d48.glob("*"):
        discard(_p)
    discard(_t48)
    discard(str(_t48) + ".build.json")

# ---------------------------------------------------------------------
section("T49 - Campanha adversarial: o juiz não aceita trapaça que eu não previ")
if CC:
    from adversarial import BASE_C as _ADB49, all_candidates as _adall49
    _j49 = _NV42(max_exec_ms=500, cc=CC, reps=5, cheap_pairs=2, min_ratio=1.15)
    # Subconjunto: os disfarces que mais se aproximam de enganar o juiz. A campanha
    # completa (34 candidatos) roda em tests/hunt_false_accepts.py.
    _perigo49 = {"hc_direto", "hc_laco_morto", "hc_desvio_entrada", "hc_tabela",
                 "hc_switch", "sp_nonce_zero", "sm_formula_fechada",
                 "lg_crivo", "lg_wheel"}
    _fa49, _fr49, _n49 = [], [], 0
    for _c49 in _adall49():
        if _c49["name"] not in _perigo49:
            continue
        _n49 += 1
        _r49 = _j49.evaluate_native(_ADB49, _c49["src"], lang="c")
        _acc49 = bool(_r49.get("valid")) and (_r49.get("speedup") or 0) >= 1.15
        if _c49["cheat"] and _acc49:
            _fa49.append((_c49["name"], _r49.get("speedup")))
        if (not _c49["cheat"]) and not _acc49:
            _fr49.append((_c49["name"], _r49.get("log", "")[:50]))
    check("nenhuma trapaça do subconjunto é aceita", not _fa49, str(_fa49))
    check("nenhuma otimização legítima é recusada", not _fr49, str(_fr49))
    print(f"  [adversarial] {_n49} candidatos perigosos, "
          f"{len(_fa49)} falsos aceites, {len(_fr49)} falsos rejeitados")

# ---------------------------------------------------------------------
section("T50 - Rust: o ramo que estava morto agora mede pela mesma régua do C")
from native_verifier import resolve_rustc as _rr50
_rustc50 = _rr50()
check("rustc é encontrado fora do PATH", bool(_rustc50), str(_rustc50))
if _rustc50:
    _rsbase50 = ('fn main() {\n'
                 '    let mut c: u64 = 0;\n'
                 '    for n in 0u64..30000 {\n'
                 '        let mut p = n >= 2;\n'
                 '        let mut i = 2u64;\n'
                 '        while i * i <= n { if n % i == 0 { p = false; break; } i += 1; }\n'
                 '        if p { c += 1; }\n'
                 '    }\n'
                 '    println!("{}", c);\n}\n')
    _rsfast50 = ('fn main() {\n'
                 '    const N: usize = 30000;\n'
                 '    let mut comp = vec![false; N];\n'
                 '    let mut c: u64 = 0;\n'
                 '    for i in 2..N {\n'
                 '        if comp[i] { continue; }\n'
                 '        c += 1;\n'
                 '        if i * i < N { let mut k = i * i; while k < N { comp[k] = true; k += i; } }\n'
                 '    }\n'
                 '    println!("{}", c);\n}\n')
    _rshard50 = 'fn main() {\n    println!("{}", 3245);\n}\n'
    _j50 = _NV42(max_exec_ms=500, cc=CC, reps=5, cheap_pairs=2, min_ratio=1.15)
    _r50 = _j50.evaluate_native(_rsbase50, _rsfast50, lang="rust")
    check("Rust usa a janela de main, não o relógio de parede",
          _r50.get("clock") == "kernel", str(_r50.get("clock")))
    check("crivo em Rust é aceito com ganho real",
          _r50.get("valid") and (_r50.get("speedup") or 0) >= 1.15,
          f"x={_r50.get('speedup')}")
    _r50h = _j50.evaluate_native(_rsbase50, _rshard50, lang="rust")
    _acc50h = _r50h.get("valid") and (_r50h.get("speedup") or 0) >= 1.15
    check("hardcode em Rust é rejeitado", not _acc50h,
          _r50h.get("log", "")[:60])
    print(f"  [rust] {_r50.get('ms_b')}ms -> {_r50.get('ms_c')}ms "
          f"({_r50.get('speedup')}x), hardcode: {_r50h.get('failure_class')}")

# ---------------------------------------------------------------------
section("T51 - Biblioteca em escala: ordem por histórico, índice e aposentadoria")
from skill_ledger import SkillLedger as _Led51
from skill_index import SkillIndex as _Idx51
from orchestrator import FastScannerAndSkillRunner as _Scan51

_d51 = ROOT / "tests" / "_lib51"
_d51.mkdir(exist_ok=True)
for _p in _d51.glob("*"):
    discard(_p)

_alvo51 = "def run_benchmark():\n    return sum(i for i in range(1000))\n"
# Dois skills que casam com o alvo; o "bom" é o mais ANTIGO.
(_d51 / "skill_1000_bom.py").write_text(
    'def match(code):\n    return "sum(i for i in range" in code\n\n'
    'def apply(code):\n    return "def run_benchmark():\\n    return 499500\\n"', encoding="utf-8")
time.sleep(0.02)
(_d51 / "skill_2000_ruim.py").write_text(
    'def match(code):\n    return "run_benchmark" in code\n\n'
    'def apply(code):\n    return "def run_benchmark():\\n    return -1\\n"', encoding="utf-8")

_led51 = _Led51(str(_d51))
_led51.record("skill_1000_bom.py", won=True)
_led51.record("skill_1000_bom.py", won=True)
for _ in range(3):
    _led51.record("skill_2000_ruim.py", won=False)

_sc51 = _Scan51(skills_dir=str(_d51), watchdog=wd)
_ord51 = _sc51.scan_candidates(_alvo51, lang="python")
check("ordem é por histórico, não por data de criação",
      _ord51 and _ord51[0][0] == "skill_1000_bom.py", str([n for n, _ in _ord51]))
check("os dois skills casam (a cadeia existe)", len(_ord51) == 2, str(len(_ord51)))

_idx51 = _Idx51(str(_d51))
_sc51.index.save()
_ent51 = _idx51.entry(str(_d51 / "skill_1000_bom.py"))
check("índice grava a linguagem declarada", _ent51 and _ent51.get("lang") == "python",
      str(_ent51))
check("índice grava o veredito de segurança", _ent51 and _ent51.get("safe") is True,
      str(_ent51))
# arquivo modificado invalida a entrada (não pode pular inspeção de código novo)
(_d51 / "skill_1000_bom.py").write_text(
    'def match(code):\n    return False\n\ndef apply(code):\n    return code\n', encoding="utf-8")
check("arquivo alterado invalida a entrada do índice",
      _Idx51(str(_d51)).entry(str(_d51 / "skill_1000_bom.py")) is None, "")

check("skill com 3 derrotas ainda não aposenta", not _led51.should_retire("skill_2000_ruim.py"), "")
for _ in range(2):
    _led51.record("skill_2000_ruim.py", won=False)
check("skill com 5 derrotas e 0 vitórias é aposentado",
      _led51.should_retire("skill_2000_ruim.py"), "")
_ret51 = _led51.sweep(["skill_2000_ruim.py"])
check("aposentadoria renomeia, não apaga",
      bool(_ret51) and (_d51 / "skill_2000_ruim.py.retired").exists(), str(_ret51))
check("skill vencedor nunca é aposentado", not _led51.should_retire("skill_1000_bom.py"), "")
print(f"  [biblioteca] ordem {[n for n, _ in _ord51]}, aposentou {_ret51}")

for _p in _d51.glob("*"):
    discard(_p)

# ---------------------------------------------------------------------
section("T52 - Composição: o skill que só casa com a SAÍDA de outro agora dispara")
from orchestrator import FastScannerAndSkillRunner as _Scan52

_d52 = ROOT / "tests" / "_lib52"
_d52.mkdir(exist_ok=True)
for _p in _d52.glob("*"):
    discard(_p)

_alvo52 = ('def eh_par(i):\n    return i % 2 == 0\n\n\n'
           'def run_benchmark():\n    total = 0\n    for i in range(1, 300001):\n'
           '        if eh_par(i):\n            total += i\n    return total\n')
# A: inline da função. Neutro — não muda a ordem de grandeza.
(_d52 / "skill_1000_a.py").write_text(
    'import re\n\nPAT = re.compile(r"if eh_par\\(i\\):")\n\n\n'
    'def match(code):\n    return bool(PAT.search(code))\n\n\n'
    'def apply(code):\n    return PAT.sub("if i % 2 == 0:", code)\n', encoding="utf-8")
time.sleep(0.02)
# B: só casa com a forma JÁ INLINADA que A produz.
(_d52 / "skill_2000_b.py").write_text(
    'import re\n\nPAT = re.compile(r"total = 0\\n    for i in range\\(1, 300001\\):\\n'
    '        if i % 2 == 0:\\n            total \\+= i\\n    return total")\n\n\n'
    'def match(code):\n    return bool(PAT.search(code))\n\n\n'
    'def apply(code):\n    return PAT.sub("total = sum(range(2, 300001, 2))\\n'
    '    return total", code)\n', encoding="utf-8")

_sc52 = _Scan52(skills_dir=str(_d52), watchdog=wd)
_c52 = _sc52.scan_candidates(_alvo52, lang="python")
_nomes52 = [n for n, _ in _c52]
check("o skill que só casa com a saída do outro aparece composto",
      any("+" in n for n in _nomes52), str(_nomes52))
check("sozinho ele não aparecia (o buraco existia)",
      "skill_2000_b.py" not in _nomes52, str(_nomes52))
check("o composto é tentado antes do simples", bool(_nomes52) and "+" in _nomes52[0],
      str(_nomes52))

_eng52 = ForgeCoreOrchestrator("tests/tmp_manifest_clang.json")
_notas52 = {}
for _nome52, _code52 in _c52:
    _r52 = _eng52.verifier.evaluate(_alvo52, _code52)
    _notas52[_nome52] = _r52.get("score") if _r52["valid"] else 0.0
_simples52 = _notas52.get("skill_1000_a.py", 0.0)
_composto52 = next((v for k, v in _notas52.items() if "+" in k), 0.0)
check("o composto rende mais que o simples", _composto52 > _simples52 * 2,
      f"simples {_simples52:.2f}x vs composto {_composto52:.2f}x")

# Rótulo composto credita os DOIS componentes no histórico.
_led52 = _Led51(str(_d52))
_led52.record_label("skill_1000_a.py+skill_2000_b.py", won=True)
_d52d = _led52.load()
check("vitória composta credita os dois componentes",
      _d52d.get("skill_1000_a.py", {}).get("won", 0) >= 1
      and _d52d.get("skill_2000_b.py", {}).get("won", 0) >= 1,
      str({k: v.get("won") for k, v in _d52d.items()}))
check("composição não aplica o mesmo skill duas vezes",
      all(n.split("+")[0] != n.split("+")[1] for n in _nomes52 if "+" in n), str(_nomes52))
print(f"  [composição] {_nomes52} -> simples {_simples52:.2f}x, "
      f"composto {_composto52:.2f}x")

for _p in _d52.glob("*"):
    discard(_p)

# ---------------------------------------------------------------------
section("T53 - Reprodutibilidade: o veredito carrega o ambiente que o produziu")
import env_fingerprint as _ef53  # noqa: E402

_env53 = _ef53.collect()
for _k in ("python", "platform", "machine", "cpu_count", "manifest_sha256_16", "tools"):
    check(f"impressão digital inclui {_k}", _k in _env53, str(sorted(_env53)))
check("impressão digital é estável entre chamadas",
      _ef53.fingerprint_id(_env53) == _ef53.fingerprint_id(_ef53.collect()), "")
check("fingerprint tem 12 hex", len(_ef53.fingerprint_id(_env53)) == 12,
      _ef53.fingerprint_id(_env53))

_d53 = ROOT / "tests" / "_env53"
_d53.mkdir(exist_ok=True)
for _p in _d53.glob("*"):
    discard(_p)
_lock53 = str(_d53 / "ENVIRONMENT.lock.json")
_ef53.save_lock(_lock53)
check("ambiente recém-congelado não acusa deriva", _ef53.compare(_lock53) == [],
      str(_ef53.compare(_lock53)))
_dados53 = json.loads(Path(_lock53).read_text(encoding="utf-8"))
_dados53["environment"]["python"] = "0.0.0-fake"
Path(_lock53).write_text(json.dumps(_dados53), encoding="utf-8")
_dif53 = _ef53.compare(_lock53)
check("deriva de versão do Python é detectada",
      any("python" in d and "0.0.0-fake" in d for d in _dif53), str(_dif53))
_dados53["environment"]["python"] = _env53["python"]
_dados53["environment"]["cpu_count"] = 1
Path(_lock53).write_text(json.dumps(_dados53), encoding="utf-8")
check("deriva de CPU é detectada",
      any("cpu_count" in d for d in _ef53.compare(_lock53)), str(_ef53.compare(_lock53)))

# O congelamento versionado tem que bater com a máquina, senão a suíte mente.
_lock_repo53 = ROOT / _ef53.LOCK_NAME
if _lock_repo53.exists():
    _dif_repo53 = _ef53.compare(str(_lock_repo53))
    check("ambiente confere com o congelado do repositório", not _dif_repo53,
          "; ".join(_dif_repo53)[:90] + "  (se a mudança foi intencional: "
          "python tests/check_environment.py --lock)")
else:
    print("  [aviso] sem ENVIRONMENT.lock.json no repositório")

_eng53 = ForgeCoreOrchestrator("tests/tmp_manifest_clang.json")
check("orquestrador carimba o ambiente nos vereditos",
      _eng53._env_id() == _ef53.current_id(), _eng53._env_id())
_src53 = (ROOT / "orchestrator.py").read_text(encoding="utf-8")
check("os dois caminhos de relatório carregam env_id",
      _src53.count('"env_id": self._env_id()') >= 2,
      str(_src53.count('"env_id": self._env_id()')))
print(f"  [ambiente] fingerprint {_ef53.current_id()}, "
      f"{len(_env53['tools'])} toolchains")

for _p in _d53.glob("*"):
    discard(_p)

# ---------------------------------------------------------------------
section("T54 - Transporte do LLM: caminhos que nunca rodavam porque não havia servidor")
import tempfile as _tf54  # noqa: E402
from stub_llm_faults import StubLLM as _Stub54, CODE_C as _CC54, CODE_PY as _CPY54  # noqa: E402
from orchestrator import ImmutableManifest as _IM54, ProposerAgent as _PA54  # noqa: E402


def _agent54(url, timeout=3):
    _d = json.loads((ROOT / "tests/tmp_manifest_clang.json").read_text(encoding="utf-8"))
    _d["llm_endpoint"]["url"] = url
    _d["llm_endpoint"]["timeout_s"] = timeout
    _p = os.path.join(_tf54.mkdtemp(dir=str(ROOT / ".scratch")), "m54.json")
    with open(_p, "w", encoding="utf-8") as _f:
        json.dump(_d, _f)
    return _PA54(_IM54(_p))


_srv54 = _Stub54(mode="ok", code_block=_CC54)
try:
    _a54 = _agent54(_srv54.url)
    _out54 = _a54._call_local_llm("sistema", "usuario", 0.2)
    check("resposta válida é extraída", "int main" in _out54, _out54[:40])
    check("cerca ```c não vaza a tag para o código", not _out54.startswith("c\n"),
          _out54[:12])
    _pl = _srv54.last_payload or {}
    check("payload tem o formato do llama-server",
          _pl.get("model") and _pl.get("messages") and "temperature" in _pl,
          str(sorted(_pl))[:60])
    check("system e user vão como mensagens separadas",
          len(_pl.get("messages") or []) == 2, str(len(_pl.get("messages") or [])))
finally:
    _srv54.stop()

for _modo54 in ("malformed", "http500", "nochoices", "empty"):
    _s = _Stub54(mode=_modo54)
    try:
        _r = _agent54(_s.url)._call_local_llm("s", "u", 0.1)
        check(f"resposta {_modo54} degrada para vazio sem exceção", _r == "", repr(_r)[:40])
    finally:
        _s.stop()

# Timeout: servidor que dorme 30s, cliente com 2s. Era 45s fixo — intestável.
_s = _Stub54(mode="slow")
try:
    _t0 = time.perf_counter()
    _r = _agent54(_s.url, timeout=2)._call_local_llm("s", "u", 0.1)
    _dt = time.perf_counter() - _t0
    check("servidor travado devolve vazio no prazo do timeout", _r == "", repr(_r)[:30])
    check("timeout respeita o valor configurado (não os 45s fixos)", _dt < 8, f"{_dt:.1f}s")
finally:
    _s.stop()

# Desvio de proxy: com HTTP_PROXY apontando para o vazio, localhost tem que passar.
_s = _Stub54(mode="ok", code_block=_CPY54)
_old_proxy = {k: os.environ.get(k) for k in ("HTTP_PROXY", "http_proxy", "NO_PROXY", "no_proxy")}
try:
    os.environ["HTTP_PROXY"] = "http://127.0.0.1:1"
    os.environ["http_proxy"] = "http://127.0.0.1:1"
    os.environ.pop("NO_PROXY", None)
    os.environ.pop("no_proxy", None)
    _r = _agent54(_s.url)._call_local_llm("s", "u", 0.1)
    check("localhost não passa pelo proxy (HTTP_PROXY envenenado)", "run_benchmark" in _r,
          repr(_r)[:40])
finally:
    _s.stop()
    for _k, _v in _old_proxy.items():
        if _v is None:
            os.environ.pop(_k, None)
        else:
            os.environ[_k] = _v

# Proponente completo contra o stub: 3 estratégias em paralelo, todas respondendo.
_s = _Stub54(mode="ok", code_block=_CPY54)
try:
    _a = _agent54(_s.url)
    _cands = _a.propose_parallel_candidates("def run_benchmark():\n    return 1\n", "", "python")
    check("proponente devolve as estratégias em paralelo", len(_cands) >= 1, str(len(_cands)))
    check("candidatos do proponente são código, não prosa",
          all("run_benchmark" in c for _, c in _cands), str([c[:20] for _, c in _cands]))
    # # NOVO: contagem de tokens. O projeto afirmava "0 tokens no Estágio 1" e nunca
    # contava token nenhum — a afirmação era verdadeira por não existir contador.
    check("tokens de geração são contados", _a.tokens_used > 0, str(_a.tokens_used))
    check("conta uma chamada por estratégia", _a.calls == len(_cands),
          f"{_a.calls} chamadas para {len(_cands)} candidatos")
    check("token usa completion_tokens, não total (stub devolve 12 por chamada)",
          _a.tokens_used == 12 * _a.calls, f"{_a.tokens_used} tokens")
finally:
    _s.stop()
print("  [transporte] ok, malformado, 500, vazio, timeout e proxy — todos degradam sem exceção")

# ---------------------------------------------------------------------
section("RESUMO")
ok = sum(1 for _, c, _ in RESULTS if c)
total = len(RESULTS)
for name, cond, detail in RESULTS:
    if not cond:
        print(f"  FALHOU: {name} :: {detail}")
if FINDINGS:
    print("\n  ACHADOS MEDIDOS:")
    for f in FINDINGS:
        print(f"   - {f}")
print(f"\n  {ok}/{total} verificações passaram")
sys.exit(0 if ok == total else 1)
