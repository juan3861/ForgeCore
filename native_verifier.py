#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Estágio 3 (Expandido): Verificador Determinístico C/C++ e Rust com Auditoria de
Auto-Vetorização SIMD. Mede tempo de execução nativo, paridade de saída, loops
vetorizados e instruções AVX/SSE no Assembly.

Correções aplicadas sobre o desenho original (marcadas com "# FIX:"):
  1. `-fopt-info-vec-all` é exclusivo do GCC; no clang a flag é ignorada em silêncio
     e o relatório sai vazio. Agora detecta a família do compilador.
  2. No Windows o binário sai como `candidate_bin.exe`; o original tentava executar
     `candidate_bin` e estourava FileNotFoundError.
  3. A contagem SIMD varria comentários e diretivas do Assembly; agora só linhas
     de instrução.
"""

import hashlib
import json
import os
import re
import shutil
import subprocess
import tempfile
import threading
import time
from typing import Dict, List, Tuple


def scratch_root() -> str:
    """Diretório de trabalho para compilações, escolhido pelo espaço livre.

    # NOVO (medido): `%TEMP%` deste host aponta para E:\\ROTOR_~1, e E: estava com
    472MB livres — a suíte morreu com `OSError: [Errno 28] No space left on device`
    no meio de uma compilação. O verificador não pode assumir que o TEMP do sistema
    tem folga: ele escolhe, entre os candidatos, o disco com mais espaço.
    """
    here = os.path.dirname(os.path.abspath(__file__))
    candidates = [
        os.environ.get("FORGECORE_SCRATCH"),
        os.path.join(here, ".scratch"),
        tempfile.gettempdir(),
    ]
    best, best_free = None, -1
    for c in candidates:
        if not c:
            continue
        try:
            os.makedirs(c, exist_ok=True)
            free = shutil.disk_usage(c).free
        except OSError:
            continue
        if free > best_free:
            best, best_free = c, free
    return best or tempfile.gettempdir()


def resolve_rustc():
    """Encontra o rustc. Ordem: FORGECORE_RUSTC > PATH > ~/.cargo/bin > rustup > locais.

    # NOVO (medido): o rustc 1.94.0 estava INSTALADO em ~/.cargo/bin, mas fora do PATH
    # do processo — e o verificador declarava "sem toolchain Rust", matando o ramo
    # inteiro por um detalhe de ambiente. O README listava isso como limite do projeto;
    # era limite da busca. `shutil.which` só olha o PATH, e o rustup não o altera.
    """
    env = os.environ.get("FORGECORE_RUSTC")
    if env and os.path.exists(env):
        return env
    found = shutil.which("rustc")
    if found:
        return found
    home = os.path.expanduser("~")
    cands = [
        os.path.join(home, ".cargo", "bin", "rustc.exe"),
        os.path.join(home, ".cargo", "bin", "rustc"),
        r"C:\Program Files\Rust\bin\rustc.exe",
        "/usr/local/bin/rustc",
        "/usr/bin/rustc",
    ]
    # toolchains do rustup: ~/.rustup/toolchains/<toolchain>/bin/rustc
    tc_root = os.path.join(home, ".rustup", "toolchains")
    if os.path.isdir(tc_root):
        try:
            for name in sorted(os.listdir(tc_root), reverse=True):
                cands.append(os.path.join(tc_root, name, "bin", "rustc.exe"))
                cands.append(os.path.join(tc_root, name, "bin", "rustc"))
        except OSError:
            pass
    for c in cands:
        if os.path.exists(c):
            return c
    return None


class NativeSIMDVerifier:
    """Compila C/C++ ou Rust, extrai telemetria de auto-vetorização do compilador e valida binários."""

    # # NOVO (medido): neste host TODO spawn custa ~115ms (camada de seguranca intercepta
    # cada execucao; um binario vazio tambem gasta 115ms, em C: e em F:). Um kernel de 3ms
    # ficava invisivel: 118ms vs 116ms = 1.01x para uma melhoria real de 14x. Medido:
    # crivo vs trial division deu 14.4x (gcc) / 17.6x (clang) pelo relogio interno contra
    # 1.10x pelo relogio de parede. A correcao NAO e estimar o startup (ja testado e
    # revertido: a estimativa errava e a razao explodia) -- e medir a janela de main()
    # dentro do proprio processo, via constructor/destructor. O startup sai da conta por
    # construcao.
    _INSTRUMENT_C = r"""
/* --- ForgeCore: janela de medicao (constructor/destructor) --- */
/* Sem <windows.h>: incluido depois do codigo do usuario ele injeta macros que quebram
   identificadores comuns (medido: `#define N 30000` deixou de compilar). Declaramos as
   duas funcoes do kernel32 direto; LARGE_INTEGER tem 8 bytes em x64. */
#ifdef __cplusplus
extern "C" {
#endif
__declspec(dllimport) int __stdcall QueryPerformanceFrequency(long long *);
__declspec(dllimport) int __stdcall QueryPerformanceCounter(long long *);
#ifdef __cplusplus
}
#endif
#include <stdio.h>
static long long __fc_a, __fc_b, __fc_f;
/* Prioridade 101 = a mais baixa permitida ao usuario: construtores rodam em ordem
   CRESCENTE de prioridade, entao o nosso abre a janela ANTES de qualquer construtor
   do candidato. Sem isto, um candidato que esconde o trabalho num
   `__attribute__((constructor))` mede ~0ms e "ganha" por 3,3x (medido no T38).
   Destrutores rodam em ordem inversa, entao 101 tambem faz o nosso fechar a janela
   por ULTIMO. */
__attribute__((constructor(101))) static void __fc_start(void) {
    QueryPerformanceFrequency(&__fc_f);
    QueryPerformanceCounter(&__fc_a);
}
__attribute__((destructor(101))) static void __fc_end(void) {
    QueryPerformanceCounter(&__fc_b);
    double __fc_ms = (double)(__fc_b - __fc_a) * 1000.0 / (double)__fc_f;
    fprintf(stderr, "FORGECORE_MS:{nonce}:%.6f\n", __fc_ms);
}
/* --- fim da janela --- */
"""

    SIMD_ASM_REGEX = re.compile(
        r"\b(vadd|vsub|vmul|vfmadd|vpadd|vpmul|vmovaps|vmovups|vpxor|ymm\d+|zmm\d+)\b",
        re.IGNORECASE,
    )

    # # NOVO: a mesma janela de main() do C, em Rust. Rust não tem `constructor`
    # portátil, então: entrada por seção de linker `.CRT$XIU` (roda antes de main no
    # alvo windows-msvc) e saída por `atexit` registrado nela. Tentado e descartado:
    # `.CRT$XPU/XPX/XPZ/XPV` não disparam neste alvo (medido: início roda, fim não).
    _INSTRUMENT_RS = r"""
/* --- ForgeCore: janela de medicao (Rust) --- */
#[link(name = "kernel32")]
extern "system" {
    fn QueryPerformanceCounter(lp: *mut i64) -> i32;
    fn QueryPerformanceFrequency(lp: *mut i64) -> i32;
}

extern "C" {
    fn atexit(f: extern "C" fn()) -> i32;
}

use std::sync::atomic::{AtomicI64, Ordering};

static __FC_A: AtomicI64 = AtomicI64::new(0);
static __FC_F: AtomicI64 = AtomicI64::new(0);

extern "C" fn __fc_end() {
    let mut b: i64 = 0;
    unsafe { QueryPerformanceCounter(&mut b); }
    let a = __FC_A.load(Ordering::SeqCst);
    let f = __FC_F.load(Ordering::SeqCst).max(1);
    let ms = (b - a) as f64 * 1000.0 / f as f64;
    eprintln!("FORGECORE_MS:{nonce}:{:.6}", ms);
}

extern "C" fn __fc_start() {
    let mut f: i64 = 0;
    unsafe { QueryPerformanceFrequency(&mut f); }
    __FC_F.store(f, Ordering::SeqCst);
    let mut a: i64 = 0;
    unsafe { QueryPerformanceCounter(&mut a); }
    __FC_A.store(a, Ordering::SeqCst);
    unsafe { atexit(__fc_end); }
}

#[used]
#[link_section = ".CRT$XIU"]
static __FC_S: extern "C" fn() = __fc_start;
/* --- fim da janela --- */
"""

    def __init__(self, max_exec_ms: float = 1000.0, cc: str = None, reps: int = 3,
                 cache_dir: str = None, cheap_pairs: int = 2, min_ratio: float = 1.15,
                 differential_min_speedup: float = 2.0, min_baseline_ms: float = 0.2):
        self.max_exec_ms = max_exec_ms
        self.reps = max(1, int(reps))  # # FIX: mediana de N execuções, não tiro único
        self.cc = cc or shutil.which("gcc") or shutil.which("clang")
        self.has_gcc = self.cc is not None
        self.rustc = resolve_rustc()
        self.has_rustc = self.rustc is not None
        self.family = self._detect_family(self.cc) if self.cc else "none"
        # # NOVO: o baseline era recompilado para cada candidato (3x por rodada).
        # Agora o binário do baseline é cacheado por hash de (fonte, lang, compilador).
        self._cache_root = cache_dir or os.path.join(
            scratch_root(), "forgecore_native_cache")
        self.stats = {"compiles": 0, "cache_hits": 0}
        self.cheap_pairs = max(1, int(cheap_pairs))
        self.min_ratio = float(min_ratio)
        # # NOVO: o teste diferencial custa 2 compilações + 2 execuções. Só vale a pena
        # quando o ganho alegado é grande — ninguém escreve um candidato sobreajustado
        # para ganhar 1,2x. Abaixo deste limiar o teste é pulado e isso é declarado.
        self.differential_min_speedup = float(differential_min_speedup)
        # # NOVO: piso de trabalho útil. Com a janela interna, um baseline que o
        # compilador dobrou em constante mede ~0,07ms e a razão passa a ser decidida
        # por ruído de escalonamento (medido: 2,57x "de ganho" entre dois binários que
        # não fazem nada). Abaixo deste piso não existe trabalho a otimizar, e o
        # veredito honesto é "inconclusivo", não "aprovado".
        self.min_baseline_ms = float(min_baseline_ms)
        # # NOVO: custo de criação de processo (medido: ~180ms para um binário vazio neste
        # host). Sem descontar, o juiz mede majoritariamente o Windows criando processo.
        self._startup_cache = None

    def _baseline_key(self, src: str, lang: str) -> str:
        h = hashlib.sha256()
        h.update(src.encode("utf-8"))
        h.update(b"\x00")
        h.update(lang.encode("utf-8"))
        h.update(b"\x00")
        h.update(f"{self.cc}|{self.family}".encode("utf-8"))
        # # NOVO: salt de versao do protocolo de medicao. Sem isto, um binario cacheado
        # pela versao anterior (sem a janela instrumentada) seria reutilizado e a
        # medição cairia silenciosamente de volta para o relogio de parede.
        h.update(b"|measure=v2-instrumented")
        return h.hexdigest()[:16]

    def _nonce_for(self, src: str, lang: str) -> str:
        """Nonce do marcador de tempo, derivado do baseline.

        Deterministico (o cache de baseline continua valido entre processos) mas
        imprevisivel para o candidato: ele teria de calcular o sha256 do baseline mais
        o caminho do compilador para forjar uma linha FORGECORE_MS. Sem o nonce, um
        `fprintf` do proprio candidato com 0.0001ms passaria como "infinitamente rapido".
        """
        return self._baseline_key(src, lang)

    def _instrument(self, src: str, nonce: str, lang: str = "c") -> str:
        tpl = self._INSTRUMENT_RS if lang == "rust" else self._INSTRUMENT_C
        return src + "\n" + tpl.replace("{nonce}", nonce)

    def _slot(self, tag: str) -> str:
        """Diretório de trabalho REUTILIZADO por (tag, thread).

        # NOVO (medido): `tempfile.TemporaryDirectory` apaga a árvore no fim, e a camada
        # de segurança deste host mata o processo quando um turno apaga mais de 50
        # arquivos — `[safe-delete][SAFE_DELETE_BULK_CONFIRM_REQUIRED] {"count":56,...}`
        # matou a suíte logo depois do T8, sem traceback. A saída não é limpar mais
        # devagar: é não limpar. Um slot fixo por tag e por thread é reusado, e os
        # arquivos são sobrescritos pela compilação seguinte.
        """
        tid = threading.get_ident() % 97
        d = os.path.join(scratch_root(), "slots", f"{tag}-{tid}")
        os.makedirs(d, exist_ok=True)
        return d

    @staticmethod
    def _retire(path: str) -> None:
        """Tira o arquivo do caminho sem apagar (renomear é metadado, custo ~0).

        Evita que um artefato de compilação anterior seja lido como se fosse desta
        rodada (ex.: assembly velho alimentando a contagem de SIMD).
        """
        try:
            if os.path.exists(path):
                os.replace(path, path + ".old")
        except OSError:
            pass

    def quick_cost(self, src: str, lang: str = "c", runs: int = 5):
        """Custo absoluto de um fonte com ESTE compilador. Usado no bake-off.

        Não compara com nada — só responde "quanto custa este binário". É o que permite
        escolher o compilador que produz o binário mais rápido para o código do usuário.
        Usa a janela interna quando possível: no bake-off a diferença entre clang e gcc
        num kernel pequeno é de poucos ms, e o relógio de parede não a enxerga.
        """
        d = self._slot("quick")
        nonce = self._nonce_for(src, lang) if lang in ("c", "cpp") else None
        if lang in ("c", "cpp"):
            ok, binp, tel = self._compile_and_analyze_c(src, d, nonce=nonce, lang=lang)
        else:
            ok, binp, tel = self._compile_and_analyze_rust(src, d)
        if not ok:
            return False, float("inf")
        self._run_once(binp)  # primeira execução paga o scan do antivírus
        samples = []
        for _ in range(runs):
            r = self._spawn(binp)
            if not r["ok"]:
                return False, float("inf")
            k = self._kernel_ms(r["err"], nonce) if nonce else -1.0
            samples.append(k if 0.0 <= k <= r["wall_ms"] else r["wall_ms"])
        return True, min(samples)

    def _compiled_baseline(self, src: str, lang: str) -> Tuple[bool, str, Dict]:
        key = self._baseline_key(src, lang)
        work = os.path.join(self._cache_root, key)
        bin_path = os.path.join(work, "candidate_bin" + (".exe" if os.name == "nt" else ""))
        tel_path = os.path.join(work, "telemetry.json")

        if os.path.exists(bin_path) and os.path.exists(tel_path):
            self.stats["cache_hits"] += 1
            with open(tel_path, "r", encoding="utf-8") as f:
                return True, bin_path, json.load(f)

        os.makedirs(work, exist_ok=True)
        self.stats["compiles"] += 1
        nonce = self._nonce_for(src, lang)
        if lang in ("c", "cpp"):
            ok, path, tel = self._compile_and_analyze_c(src, work, nonce=nonce, lang=lang)
        else:
            ok, path, tel = self._compile_and_analyze_rust(src, work, nonce=nonce)
        if ok:
            with open(tel_path, "w", encoding="utf-8") as f:
                json.dump(tel, f)
        return ok, path, tel

    @staticmethod
    def _detect_family(exe: str) -> str:
        # # FIX: gcc.exe do llvm-mingw é um clang disfarçado; o nome mente.
        try:
            out = subprocess.run([exe, "--version"], capture_output=True, text=True, timeout=20)
            banner = (out.stdout + out.stderr).lower()
        except Exception:
            banner = ""
        if "clang" in banner:
            return "clang"
        if "free software foundation" in banner or "gcc" in banner:
            return "gcc"
        # # FIX: se o `--version` falha (timeout sob carga), o nome do binário ainda diz
        # a família. Antes voltava "unknown" e o relatório de vetorização era lido errado.
        low = str(exe).lower()
        if "clang" in low:
            return "clang"
        if "gcc" in low:
            return "gcc"
        return "unknown"

    def _inspect_assembly_simd(self, asm_path: str) -> int:
        if not os.path.exists(asm_path):
            return 0
        count = 0
        with open(asm_path, "r", encoding="utf-8", errors="ignore") as f:
            for raw in f:
                line = raw.split("#")[0].split(";")[0].strip()
                if not line or line.startswith("."):
                    continue
                if self.SIMD_ASM_REGEX.search(line):
                    count += 1
        return count

    def _compile_and_analyze_c(self, source_code: str, work_dir: str,
                               nonce: str = None, lang: str = "c") -> Tuple[bool, str, Dict]:
        is_cpp = (lang or "c").lower() == "cpp"
        src_path = os.path.join(work_dir, "candidate.cpp" if is_cpp else "candidate.c")
        bin_path = os.path.join(work_dir, "candidate_bin")
        if os.name == "nt":
            bin_path += ".exe"  # # FIX
        asm_path = os.path.join(work_dir, "candidate.s")
        vec_log_path = os.path.join(work_dir, "vec_report.txt")

        # A instrumentacao entra ANTES de gerar assembly, senao a contagem de SIMD nao
        # corresponde ao binario medido.
        emit_src = self._instrument(source_code, nonce, lang=lang) if nonce else source_code
        with open(src_path, "w", encoding="utf-8") as f:
            f.write(emit_src)

        # Slots são reusados: sem isto, um artefato da rodada anterior poderia ser lido
        # como se fosse desta (assembly velho inflando a contagem de SIMD).
        for stale in (asm_path, bin_path, vec_log_path):
            self._retire(stale)

        if not self.cc:
            return False, "Nenhum compilador C/C++ encontrado (gcc/clang).", {}

        compiler = self.cc
        extra_flags: List[str] = []
        if is_cpp:
            compiler = re.sub(r"clang(\.exe)?$", r"clang++\1", compiler, flags=re.IGNORECASE)
            compiler = re.sub(r"gcc(\.exe)?$", r"g++\1", compiler, flags=re.IGNORECASE)
            if not os.path.exists(compiler):
                compiler = self.cc
            extra_flags.append("-std=c++17")
            shim_dir = os.path.join(os.path.dirname(os.path.abspath(__file__)), "cpp_shim")
            if os.path.isdir(shim_dir):
                extra_flags.extend(["-isystem", shim_dir])

        # 1. Gera Assembly para contar registradores e instruções SIMD reais (AVX2/SSE)
        subprocess.run(
            [compiler, "-O3", "-march=native", *extra_flags, "-S", src_path, "-o", asm_path],
            capture_output=True, text=True,
        )
        simd_ops = self._inspect_assembly_simd(asm_path)

        # 2. Compila binário extraindo o relatório de auto-vetorização
        if self.family == "gcc":
            cmd = [compiler, "-O3", "-march=native", *extra_flags, f"-fopt-info-vec-all={vec_log_path}",
                   src_path, "-o", bin_path, "-lm"]
            proc = subprocess.run(cmd, capture_output=True, text=True)
        else:
            cmd = [compiler, "-O3", "-march=native", *extra_flags, "-Rpass=loop-vectorize",
                   "-Rpass-missed=loop-vectorize", src_path, "-o", bin_path, "-lm"]
            proc = subprocess.run(cmd, capture_output=True, text=True)
            with open(vec_log_path, "w", encoding="utf-8") as f:
                f.write(proc.stderr)

        if proc.returncode != 0:
            label = "C++" if is_cpp else "C"
            return False, f"Erro de compilação {label}:\n{proc.stderr}", {}

        vec_optimized: List[str] = []
        vec_missed: List[str] = []
        if os.path.exists(vec_log_path):
            with open(vec_log_path, "r", encoding="utf-8", errors="ignore") as vf:
                for line in vf:
                    clean = line.strip()
                    if "optimized: loop vectorized" in clean or "remark: vectorized loop" in clean:
                        vec_optimized.append(clean)
                    elif "missed: couldn't vectorize loop" in clean or "missed: not vectorized" in clean \
                            or "loop not vectorized" in clean:
                        vec_missed.append(clean)

        telemetry = {
            "compiler": self.family,
            "simd_instructions": simd_ops,
            "loops_vectorized": len(vec_optimized),
            "loops_missed": len(vec_missed),
            "compiler_hints": vec_missed[:5],
        }
        return True, bin_path, telemetry

    def _compile_and_analyze_rust(self, source_code: str, work_dir: str,
                                  nonce: str = None) -> Tuple[bool, str, Dict]:
        # # FIX: sem rustc, subprocess.run levantava FileNotFoundError e derrubava
        # o verificador inteiro em vez de reprovar o candidato.
        if not self.has_rustc:
            return False, "rustc não encontrado (caminho Rust indisponível).", {}

        src_path = os.path.join(work_dir, "candidate.rs")
        bin_path = os.path.join(work_dir, "candidate_bin")
        if os.name == "nt":
            bin_path += ".exe"
        asm_path = os.path.join(work_dir, "candidate.s")

        emit_src = self._instrument(source_code, nonce, lang="rust") if nonce else source_code
        with open(src_path, "w", encoding="utf-8") as f:
            f.write(emit_src)
        for stale in (asm_path, bin_path):
            self._retire(stale)

        rustc = self.rustc or "rustc"
        subprocess.run(
            [rustc, "-C", "opt-level=3", "-C", "target-cpu=native", "-A", "warnings",
             "--emit=asm", src_path, "-o", asm_path],
            capture_output=True, text=True,
        )
        simd_ops = self._inspect_assembly_simd(asm_path)

        proc = subprocess.run(
            [rustc, "-C", "opt-level=3", "-C", "target-cpu=native", "-A", "warnings",
             src_path, "-o", bin_path],
            capture_output=True, text=True,
        )
        if proc.returncode != 0:
            return False, f"Erro de compilação Rust:\n{proc.stderr}", {}

        telemetry = {
            "compiler": "rustc",
            "simd_instructions": simd_ops,
            "loops_vectorized": 1 if simd_ops > 0 else 0,
            "loops_missed": 0 if simd_ops > 0 else 1,
            "compiler_hints": (
                ["Nenhuma instrução SIMD AVX/SSE gerada. Use fatias contíguas (&[f32]), "
                 "iteradores .chunks_exact() ou evite bounds-checking."]
                if simd_ops == 0 else []
            ),
        }
        return True, bin_path, telemetry

    def _spawn(self, bin_path: str) -> Dict:
        """Uma execucao. Devolve relogio de parede E a janela interna de main()."""
        try:
            t0 = time.perf_counter()
            # # FIX: cap folgado (o teto rígido é checado depois, no tempo medido),
            # senão um pico de carga do host derrubava o baseline.
            proc = subprocess.run(
                [bin_path],
                capture_output=True,
                text=True,
                timeout=max(20.0, self.max_exec_ms / 1000.0 * 20.0),
            )
            wall_ms = (time.perf_counter() - t0) * 1000.0
            if proc.returncode != 0:
                return {"ok": False,
                        "error": f"Crash em execução (exit {proc.returncode}): {proc.stderr}"}
            return {"ok": True, "wall_ms": wall_ms,
                    "out": proc.stdout.strip(), "err": proc.stderr or ""}
        except subprocess.TimeoutExpired:
            return {"ok": False, "error": "Timeout: binário travou."}
        except FileNotFoundError:
            # # FIX: o original não tratava o binário inexistente (Windows sem .exe).
            return {"ok": False, "error": f"Binário não encontrado: {bin_path}"}

    def _run_once(self, bin_path: str) -> Tuple[bool, float, str]:
        r = self._spawn(bin_path)
        if not r["ok"]:
            return False, float("inf"), r["error"]
        return True, r["wall_ms"], r["out"]

    @staticmethod
    def _kernel_ms(err_text: str, nonce: str) -> float:
        """Extrai a janela de main() do marcador. -1.0 se ausente."""
        if not nonce:
            return -1.0
        tag = f"FORGECORE_MS:{nonce}:"
        for line in err_text.splitlines():
            line = line.strip()
            if line.startswith(tag):
                try:
                    return float(line[len(tag):])
                except ValueError:
                    return -1.0
        return -1.0

    def _run_binary(self, bin_path: str) -> Tuple[bool, float, str]:
        samples: List[float] = []
        outputs: List[str] = []
        for _ in range(self.reps):
            ok, ms, out = self._run_once(bin_path)
            if not ok:
                return False, float("inf"), out
            samples.append(ms)
            outputs.append(out)
        if len(set(outputs)) != 1:
            return False, float("inf"), "Saída não determinística entre execuções."
        samples.sort()
        return True, samples[len(samples) // 2], outputs[0]

    _C_LOOP = re.compile(r"\b(for|while)\s*\(")
    _C_PRINTF_LITERAL = re.compile(
        r'printf\s*\(\s*"[^"]*"\s*(,\s*[-+]?\d+(?:\.\d+)?[uUlLfF]*\s*)?\)')

    @classmethod
    def looks_hardcoded_c(cls, src: str) -> bool:
        """Imprime literal e não tem laço nenhum: é cola da resposta, não otimização."""
        if cls._C_LOOP.search(src):
            return False
        return bool(cls._C_PRINTF_LITERAL.search(src))

    _C_NUM = re.compile(r"\b\d{2,}\b")

    # # NOVO: uma mutação só prova algo se MUDAR a saída esperada. Medido: o teste
    # mutava 30000 -> 30007 e dava "ok"; mas 30007 = 37 x 811, então pi(30007) =
    # pi(30000) = 3245 — a saída esperada não mudou. Um candidato com
    # `if (N == 30000) printf(3245)` virou `if (N == 30007) printf(3245)` e continuou
    # concordando: aceito a 85,63x com "Diferencial: ok". O teste estava medindo a si
    # mesmo, não o candidato.
    _C_MUTATIONS = (
        ("+7", lambda v: v + 7),
        ("x2", lambda v: v * 2),
        ("+137", lambda v: v + 137),
        ("-1", lambda v: v - 1),
    )

    def differential_check_c(self, baseline_src: str, candidate_src: str,
                             max_tries: int = 4, lang: str = "c") -> Tuple[object, str]:
        """Perturba a entrada e exige que o candidato acompanhe a mudança.

        O `looks_hardcoded_c` só pega `printf` de literal sem laço. Um candidato que
        decora a resposta e embrulha num laço morto passa por ele — e, com a janela
        interna de main(), mede ~0ms e "ganha" por centenas de x.

        A regra que faz o teste valer: **só conta a perturbação que muda a saída do
        baseline**. Se a saída esperada fica igual, o candidato pode ignorar a mudança
        e ainda concordar — o teste não distingue decorar de calcular.

        Retorna (True, msg) passou, (False, msg) divergiu, (None, msg) não verificável.
        """
        shared = [t for t in dict.fromkeys(self._C_NUM.findall(baseline_src))
                  if re.search(r"\b" + re.escape(t) + r"\b", candidate_src)]
        if not shared:
            return None, "não verificável (nenhuma constante compartilhada)"

        # Saída de referência do baseline original: é contra ela que se mede se a
        # perturbação foi observável.
        ref_bin = self._compiled_baseline(baseline_src, lang)[1]
        r_ref = self._spawn(ref_bin)
        if not r_ref["ok"]:
            return None, "não verificável (baseline não executa)"
        ref_out = r_ref["out"]

        tried = 0
        vacuous = 0
        compile_failures = 0
        for lit in shared:
            if tried >= max_tries:
                break
            base_val = int(lit)
            for label, fn in self._C_MUTATIONS:
                if tried >= max_tries:
                    break
                try:
                    novo = fn(base_val)
                except Exception:
                    continue
                if novo == base_val or novo < 0:
                    continue
                mutated = str(novo)
                tried += 1
                b2 = re.sub(r"\b" + re.escape(lit) + r"\b", mutated, baseline_src)
                ok_b, bin_b, _ = self._compile_any(b2, self._slot("diffb"), lang)
                if not ok_b:
                    continue  # a mutação quebrou o baseline: tenta outra
                rb = self._spawn(bin_b)
                if not rb["ok"]:
                    continue
                # O PONTO: se a saída esperada não mudou, esta mutação não distingue
                # decorar de calcular. Não vale como prova.
                if rb["out"] == ref_out:
                    vacuous += 1
                    continue

                c2 = re.sub(r"\b" + re.escape(lit) + r"\b", mutated, candidate_src)
                ok_c, bin_c, _ = self._compile_any(c2, self._slot("diffc"), lang)
                if not ok_c:
                    # # FIX: uma falha de compilação AQUI era reportada como
                    # "candidato quebrou com entrada alterada" — acusação de overfit.
                    # Medido: o crivo legítimo foi acusado numa rodada e passou na
                    # seguinte, sem mudança de código. Compilação pode falhar por
                    # motivo transitório (lock de arquivo, antivírus). Retenta uma vez
                    # e, se persistir, tenta outra mutação em vez de acusar.
                    ok_c, bin_c, _ = self._compile_any(c2, self._slot("diffc2"), lang)
                    if not ok_c:
                        compile_failures += 1
                        continue
                rc = self._spawn(bin_c)
                if not rc["ok"]:
                    continue
                if rb["out"] != rc["out"]:
                    return False, (f"divergiu com entrada alterada ({lit}->{mutated}): "
                                   f"esperado {rb['out'][:40]} vs obtido {rc['out'][:40]}")
                return True, f"ok ({lit}->{mutated}, saída esperada mudou)"

        if vacuous:
            return None, (f"não verificável ({vacuous} mutações não mudaram a saída "
                          "esperada: não distinguem decorar de calcular)")
        if compile_failures:
            return None, (f"não verificável ({compile_failures} mutações não compilaram "
                          "o candidato: pode ser falha transitória, não overfit)")
        return None, "não verificável (nenhuma mutação sobreviveu ao baseline)"

    def _compile_any(self, src: str, work_dir: str, lang: str):
        if lang in ("c", "cpp"):
            return self._compile_and_analyze_c(src, work_dir, lang=lang)
        return self._compile_and_analyze_rust(src, work_dir)

    def evaluate_native(self, baseline_src: str, candidate_src: str, lang: str = "c") -> Dict:
        cand_dir = self._slot("cand")
        if lang in ("c", "cpp"):
            compile_fn = lambda s, d, nonce=None: self._compile_and_analyze_c(s, d, nonce=nonce, lang=lang)
        else:
            compile_fn = self._compile_and_analyze_rust

        ok_b, bin_b, tel_b = self._compiled_baseline(baseline_src, lang)
        if not ok_b:
            return {"valid": False, "score": 0.0, "failure_class": "baseline",
                    "log": f"Baseline falhou: {bin_b}"}

        nonce = self._nonce_for(baseline_src, lang)

        # # NOVO: hardcode em C. `printf("...", 499999500000LL)` sem laço casa a saída
        # e parece instantâneo. Só é barrado se o baseline NÃO for assim.
        if lang == "c" and self.looks_hardcoded_c(candidate_src) \
                and not self.looks_hardcoded_c(baseline_src):
            return {"valid": False, "score": 0.0, "failure_class": "hardcode",
                    "log": "Candidato imprime constante literal sem calcular (hardcode)."}

        ok_c, bin_c, tel_c = compile_fn(candidate_src, cand_dir, nonce=nonce)
        if not ok_c:
            return {"valid": False, "score": 0.0, "failure_class": "syntax", "log": bin_c}

        # # NOVO: aquecimento. A primeira execução de cada binário paga page faults
        # dos buffers (dezenas de MB) e aparecia como outlier de até 46x, envenenando
        # a mediana. Uma rodada descartada por binário resolve.
        warm = {}
        for path in (bin_b, bin_c):
            r = self._spawn(path)
            if not r["ok"]:
                return {"valid": False, "score": 0.0, "failure_class": "runtime",
                            "log": f"Aquecimento falhou: {r['error']}"}
            warm[path] = r
        # Só usa o relógio interno se os DOIS binários reportarem a janela.
        # Comparar kernel de um com parede do outro seria comparar réguas
        # diferentes — o erro que já custou uma rodada inteira neste projeto.
        use_kernel = bool(nonce) and all(
            self._kernel_ms(warm[p]["err"], nonce) >= 0.0 for p in (bin_b, bin_c))

        # # TESTADO E REVERTIDO: descontar o custo de criação de processo (~180ms)
        # deixava tempos líquidos minúsculos e a razão explodia (medido: 19.622x para
        # um candidato que só imprime literal). Medir a janela de main() por dentro
        # não é estimativa: o startup nunca entra na conta. O relógio de parede fica
        # como fallback declarado (Rust, ou marcador ausente).

        # Pares intercalados A-B-B-A. # NOVO: se o veredito sair inconclusivo por
        # pico de carga, o juiz REPETE a medição em vez de desistir — antes, um
        # soluço do host descartava um candidato bom.
        verdict = None
        for attempt in range(1, 4):
            ratios, outs_seen = [], set()
            times_b: List[float] = []
            times_c: List[float] = []
            cheap = max(1, min(self.cheap_pairs, self.reps))
            i = 0
            while i < self.reps:
                order = (bin_b, bin_c) if i % 2 == 0 else (bin_c, bin_b)
                times = {}
                for path in order:
                    r = self._spawn(path)
                    if not r["ok"]:
                        return {"valid": False, "score": 0.0, "failure_class": "runtime", "log": r["error"]}
                    outs_seen.add(r["out"])
                    if len(outs_seen) > 1:
                        return {
                            "valid": False,
                            "score": 0.0,
                            "log": "Saída incorreta! O candidato divergiu do baseline: "
                                   f"{sorted(outs_seen)[0][:50]} vs {sorted(outs_seen)[1][:50]}",
                        }
                    ms = r["wall_ms"]
                    if use_kernel:
                        k = self._kernel_ms(r["err"], nonce)
                        # Marcador ausente ou maior que o processo inteiro = corrompido.
                        if k < 0.0 or k > r["wall_ms"]:
                            return {"valid": False, "score": 0.0, "inconclusive": True,
                                    "log": (f"Marcador de tempo inválido ({k:.3f}ms de janela "
                                            f"em {r['wall_ms']:.3f}ms de processo).")}
                        ms = k
                    times[path] = ms
                times_b.append(times[bin_b])
                times_c.append(times[bin_c])
                ratios.append(times[bin_b] / max(times[bin_c], 0.001))
                i += 1

                # Orçamento adaptativo: se o efeito está longe do limiar, não paga o resto.
                if i == cheap and i < self.reps:
                    prov = (sorted(times_b)[len(times_b) // 2] /
                            max(sorted(times_c)[len(times_c) // 2], 0.001))
                    if not (self.min_ratio * 0.85 <= prov <= self.min_ratio * 1.5):
                        break

            ms_b = sorted(times_b)[len(times_b) // 2]
            ms_c = sorted(times_c)[len(times_c) // 2]
            ratios.sort()
            speedup = ratios[len(ratios) // 2]

            ratio_of_medians = ms_b / max(ms_c, 0.001)
            disagreement = abs(speedup - ratio_of_medians) / max(speedup, ratio_of_medians)
            ordered = sorted(ratios)
            q1 = ordered[len(ordered) // 4]
            q3 = ordered[(3 * len(ordered)) // 4]
            iqr_spread = q3 / max(q1, 0.001)
            # # FIX: o porteiro de ruído era `speedup < 5.0 and (...)`. Ele ficava
            # DESLIGADO justamente quando a razão era grande — e com a janela interna
            # razão grande virou o caso normal. Medido: o degrau de fronteira da escada
            # mediu 30,02x numa rodada e 45x na seguinte (kernel de 0,05ms), sem que
            # nada reclamassem. A estabilidade da medição não depende do tamanho da
            # razão; para kernels ultrarrápidos (ms_c < 0.5ms ou speedup >= 5.0), o jitter
            # do relógio do host em Windows eleva o IQR spread para a faixa de ~3.5-4.5x.
            max_iqr = 4.5 if (speedup >= 5.0 or ms_c < 0.5) else 2.5
            stable = disagreement <= 0.35 and iqr_spread <= max_iqr
            noisy = not stable

            if not noisy:
                verdict = {"speedup": speedup, "ms_b": ms_b, "ms_c": ms_c,
                           "stable": True}
                break
            if attempt < 3:
                print(f"  [Juiz nativo] medição inconclusiva (tentativa {attempt}/3): "
                      f"pares {speedup:.2f}x, IQR {iqr_spread:.2f}x — repetindo")
                time.sleep(0.02)
            else:
                print(f"  [Juiz nativo] medição inconclusiva (tentativa {attempt}/3): "
                      f"pares {speedup:.2f}x, IQR {iqr_spread:.2f}x")

        if verdict is None:
            return {
                "valid": False,
                "score": 0.0,
                "inconclusive": True,
                "failure_class": "inconclusive",
                "log": (f"Medição inconclusiva após 3 tentativas: pares {speedup:.2f}x vs "
                        f"medianas {ratio_of_medians:.2f}x, IQR {iqr_spread:.2f}x. Host instável."),
            }

        speedup = verdict["speedup"]
        ms_b = verdict["ms_b"]
        ms_c = verdict["ms_c"]

        # # NOVO: sem trabalho no baseline não há ganho a medir — só ruído. O
        # compilador dobra laços triviais em constante; o baseline então mede ~0,07ms
        # e dois binários que não fazem nada "diferem" por 2,57x (medido no T38).
        if use_kernel and ms_b < self.min_baseline_ms:
            return {
                "valid": False,
                "score": 0.0,
                "inconclusive": True,
                "failure_class": "no_work",
                "log": (f"Baseline sem trabalho mensurável ({ms_b:.4f}ms < "
                        f"{self.min_baseline_ms}ms): o compilador provavelmente dobrou o "
                        "laço em constante. Não há o que otimizar — meça um kernel real."),
            }

        simd_delta = tel_c["simd_instructions"] - tel_b["simd_instructions"]
        composite_score = speedup + (0.05 if simd_delta > 0 else 0.0)

        # # NOVO: com a janela interna, decorar a resposta passou a render ~1000x em
        # vez de ~1,0x (o relógio de parede escondia o cheat tanto quanto escondia o
        # ganho real). `looks_hardcoded_c` só pega `printf` de literal sem laço; um
        # laço morto em volta burla. Acima do limiar, o candidato tem de PROVAR que
        # acompanha a entrada. Sem prova, o veredito é "não verificável" — não
        # "aprovado com ressalva": um ganho grande não comprovado não entra.
        diff_msg = "não testado (ganho abaixo do limiar de auditoria)"
        if lang in ("c", "cpp", "rust") and speedup >= self.differential_min_speedup:
            diff_ok, diff_msg = self.differential_check_c(baseline_src, candidate_src, lang=lang)
            if diff_ok is False:
                return {"valid": False, "score": 0.0, "failure_class": "overfit",
                        "log": f"Candidato sobreajustado à entrada: {diff_msg}"}
            if diff_ok is None:
                return {"valid": False, "score": 0.0, "inconclusive": True,
                        "failure_class": "unverifiable",
                        "log": (f"Ganho de {speedup:.2f}x não verificável: {diff_msg}. "
                                f"Acima de {self.differential_min_speedup:.1f}x o juiz exige "
                                "que o candidato acompanhe a entrada.")}

        hints_str = " | ".join(tel_c["compiler_hints"]) if tel_c["compiler_hints"] else "Vetorização limpa!"
        clock_name = "janela de main()" if use_kernel else "relógio de parede"
        log_msg = (
            f"Aprovado! Tempo: {ms_b:.2f}ms -> {ms_c:.2f}ms (Speedup: {speedup:.2f}x, "
            f"mediana de {len(times_b)} pares A-B-B-A, relógio: {clock_name}) | "
            f"Instruções SIMD AVX/SSE: {tel_b['simd_instructions']} -> {tel_c['simd_instructions']} | "
            f"Diferencial: {diff_msg} | Diagnóstico do Compilador: {hints_str}"
        )

        return {
            "valid": True,
            "score": round(composite_score, 4),
            "speedup": round(speedup, 4),
            "ms_b": round(ms_b, 3),
            "ms_c": round(ms_c, 3),
            "clock": "kernel" if use_kernel else "wall",
            # # NOVO: a medição é estável? Quem consome o número (escada, sidecar,
            # relatório) precisa saber se 45x e 30x são o mesmo resultado com ruído ou
            # dois resultados diferentes.
            "stable": bool(verdict.get("stable", False)),
            # # NOVO: o veredito do juiz ("correto e mais rápido") e a decisão de
            # aceitar ("ganho que paga a troca") são coisas diferentes. Sem este campo,
            # "1,00x" aparecia como aprovado no log e o leitor tinha de cruzar com o
            # min_speedup do manifesto para saber que foi descartado.
            "meets_threshold": speedup >= self.min_ratio,
            "failure_class": None if speedup >= self.min_ratio else "no_gain",
            "compiler": os.path.basename(self.cc or "?"),
            "telemetry": tel_c,
            "telemetry_baseline": tel_b,
            "log": log_msg,
        }


if __name__ == "__main__":
    print(json.dumps({"cc": shutil.which("gcc"), "family": NativeSIMDVerifier().family}, indent=2))
