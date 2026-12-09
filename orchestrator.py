#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
ForgeCore: Orquestrador Autônomo Proponente-Verificador com Extração de Skill Files.
Projetado para baixa latência via llama.cpp local e verificação determinística.

Porte fiel do desenho original (share.gemini.google) com correções de defeitos reais
encontrados ao executar em Windows. Cada correção está marcada com "# FIX:".
"""

import ast
import concurrent.futures
import glob
import hashlib
import importlib.util
import json
import os
import re
import signal
import subprocess
import sys
import tempfile
import time
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Dict, List, Optional, Tuple

# Permite que Skill Files distilados importem skill_helpers_c mesmo quando o
# orquestrador é carregado de outro diretório (ex.: tests/run_tests.py).
_HERE = os.path.dirname(os.path.abspath(__file__))
if _HERE not in sys.path:
    sys.path.insert(0, _HERE)

from procguard import MemoryWatcher  # noqa: E402

_HARNESS_MARKER = "__FORGECORE__"


def resolve_cc(manifest: "ImmutableManifest") -> Optional[str]:
    """Ordem: FORGECORE_CC > manifest.native_toolchain.cc > PATH."""
    import shutil as _sh

    env = os.environ.get("FORGECORE_CC")
    if env and os.path.exists(env):
        return env
    declared = (manifest.data.get("native_toolchain") or {}).get("cc")
    if declared and os.path.exists(declared):
        return declared
    return _sh.which("gcc") or _sh.which("clang")


def resolve_compilers(manifest: "ImmutableManifest"):
    """Portfólio de compiladores disponíveis: [(nome, caminho), ...].

    # NOVO: compilador é eixo de otimização, não detalhe de build. Medido neste host:
    # GCC 16.2.0 é 1.70x mais rápido que clang na redução float (165ms vs 280ms, mesma
    # saída). O juiz compila cada candidato com todos e fica com o melhor resultado.
    """
    declared = (manifest.data.get("native_toolchain") or {}).get("compilers") or []
    out = [(c["name"], c["path"]) for c in declared
           if c.get("path") and os.path.exists(c["path"])]
    if out:
        return out
    single = resolve_cc(manifest)
    return [("default", single)] if single else []


# =====================================================================
# ESTÁGIO 0: NÚCLEO DE ESTADO IMUTÁVEL E WATCHDOG
# =====================================================================

def hard_kill(exit_code: int = 137) -> None:
    """# FIX: signal.SIGKILL não existe no Windows (AttributeError)."""
    try:
        if os.name == "nt":
            import ctypes
            k32 = ctypes.windll.kernel32
            k32.TerminateProcess(k32.GetCurrentProcess(), exit_code)
        else:
            os.kill(os.getpid(), signal.SIGKILL)
    finally:
        os._exit(exit_code)


def path_is_within(child: Path, parent: Path) -> bool:
    """# FIX: startswith em string aceitava 'workspace_evil' como 'workspace'."""
    c = os.path.normcase(os.path.abspath(str(child)))
    p = os.path.normcase(os.path.abspath(str(parent)))
    try:
        return os.path.commonpath([c, p]) == p
    except ValueError:
        return False


class ImmutableManifest:
    def __init__(self, path: str = "manifest.json"):
        with open(path, "r", encoding="utf-8") as f:
            self._data = json.load(f)

    @property
    def data(self) -> dict:
        return self._data


def _dotted(node: ast.AST) -> str:
    """Reconstrói 'os.system' a partir de um ast.Attribute."""
    parts: List[str] = []
    cur = node
    while isinstance(cur, ast.Attribute):
        parts.append(cur.attr)
        cur = cur.value
    if isinstance(cur, ast.Name):
        parts.append(cur.id)
    return ".".join(reversed(parts))


class SecurityWatchdog:
    """Monitora código e comandos antes da execução para impedir ações destrutivas."""

    def __init__(self, manifest: ImmutableManifest):
        self.policy = manifest.data["security_policy"]
        self.allowed_paths = [Path(p).resolve() for p in self.policy["allowed_Write_paths"]]
        self.forbidden = set(self.policy["forbidden_imports"])
        self.forbidden_modules = {f.split(".")[0] for f in self.forbidden}
        self.forbidden_calls = set(self.policy.get("forbidden_calls", []))
        self.forbidden_attrs = set(self.policy.get("forbidden_attributes", []))

    def inspect_code(self, code: str) -> Tuple[bool, str]:
        for token in self.policy["Forbidden_shell_tokens"]:
            if token in code:
                return False, f"VIOLAÇÃO CRÍTICA: Token proibido detectado ({token})"

        try:
            tree = ast.parse(code)
        except SyntaxError as e:
            return False, f"Erro de Sintaxe na AST: {e}"

        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    root = alias.name.split(".")[0]
                    if alias.name in self.forbidden or root in self.forbidden_modules:
                        return False, f"VIOLAÇÃO AST: Import bloqueado ({alias.name})"
            elif isinstance(node, ast.ImportFrom):
                mod = node.module or ""
                root = mod.split(".")[0]
                if mod in self.forbidden or root in self.forbidden_modules:
                    return False, f"VIOLAÇÃO AST: Import bloqueado ({mod})"
                for alias in node.names:
                    if f"{mod}.{alias.name}" in self.forbidden:
                        return False, f"VIOLAÇÃO AST: Import bloqueado ({mod}.{alias.name})"
            elif isinstance(node, ast.Call):
                name = _dotted(node.func)
                # Só bloqueia builtin PURO. `re.compile(...)` é regex, não o builtin
                # compile — bloquear por sufixo mataria todo skill baseado em regex.
                if name in self.forbidden or ("." not in name and name in self.forbidden_calls):
                    return False, f"VIOLAÇÃO AST: Chamada bloqueada ({name})"
            elif isinstance(node, ast.Attribute):
                # # FIX: `__import__('os').system(...)` e `().__class__.__bases__`
                # passavam direto pela malha antiga.
                if node.attr in self.forbidden_attrs:
                    return False, f"VIOLAÇÃO AST: Atributo perigoso ({node.attr})"
                full_call = _dotted(node)
                if full_call in self.forbidden:
                    return False, f"VIOLAÇÃO AST: Chamada bloqueada ({full_call})"
            elif isinstance(node, ast.Name):
                if node.id in self.forbidden_calls or node.id in self.forbidden_attrs:
                    return False, f"VIOLAÇÃO AST: Nome bloqueado ({node.id})"

        return True, "OK"

    def enforce_path_safety(self, target_path: str):
        resolved = Path(target_path).resolve()
        if not any(path_is_within(resolved, allowed) for allowed in self.allowed_paths):
            print(f"[WATCHDOG] Tentativa de escrita fora do sandbox: {resolved}. Disparando kill.")
            hard_kill()


# =====================================================================
# ESTÁGIO 1: FAST SCANDISK & EXECUTOR DE SKILL FILES (0 TOKENS)
# =====================================================================
class FastScannerAndSkillRunner:
    """Varre a árvore de arquivos/AST e aplica Skill Files existentes em milissegundos."""

    def __init__(self, skills_dir: str = "./skills", watchdog: Optional["SecurityWatchdog"] = None,
                 max_input_kb: int = 512):
        self.skills_dir = skills_dir
        self.watchdog = watchdog
        # # NOVO: teto de entrada. Skill roda in-process e não dá para interromper um
        # regex com backtracking catastrófico; limitar o tamanho do texto limita o dano.
        self.max_input_kb = int(max_input_kb or 0)
        # # NOVO: caches por (caminho, mtime). Sem eles, cada varredura reimportava e
        # reinspecionava TODOS os skills: medido 3.7ms por skill, ou seja 370ms com 100
        # skills — a promessa de "milissegundos" morria conforme a biblioteca crescia.
        self._module_cache: Dict[str, Tuple[float, object]] = {}
        self._inspect_cache: Dict[str, Tuple[float, Tuple[bool, str]]] = {}
        os.makedirs(self.skills_dir, exist_ok=True)
        # # NOVO: registro de efetividade. A ordem era "mais recente primeiro" — um skill
        # nunca testado passava na frente de um que já ganhou dez vezes, e cada skill
        # ruim no topo custa um ciclo inteiro de medição no Estágio 1.
        from skill_ledger import SkillLedger
        from skill_index import SkillIndex
        from skill_ppr_memory import SkillPPRMemory
        self.ledger = SkillLedger(self.skills_dir)
        # # NOVO: índice persistente. A inspeção AST custava 3,47ms por skill e era
        # refeita a cada processo (o cache era só em memória): 500 skills = 4,4s frios.
        # Agora um `stat` barato substitui o parse quando o arquivo não mudou.
        self.index = SkillIndex(self.skills_dir)
        # # NOVO (Fase D — AetherMind): memória associativa hipocampal com Personalized
        # PageRank para recuperação estrutural de skills e predição de composições A->B.
        self.ppr_memory = SkillPPRMemory(self.skills_dir)
        # # NOVO: composição. Todo skill era aplicado ao código ORIGINAL, então um skill
        # que só casa com a SAÍDA de outro nunca disparava. Medido: A transforma o laço
        # em `sum()`, B casa com `sum()` e fecha a forma — B ficava invisível.
        # `compose_beam` limita quantos compostos entram: cada candidato custa um ciclo
        # de juiz, e o Estágio 1 precisa continuar barato.
        self.compose_depth = 2
        self.compose_beam = 2

    def _load_skill(self, path: str):
        """Importa o skill uma vez por versão do arquivo."""
        mtime = os.path.getmtime(path)
        cached = self._module_cache.get(path)
        if cached and cached[0] == mtime:
            return cached[1]

        # Veredito de segurança: memória -> índice em disco -> inspeção completa.
        ent = self.index.entry(path)
        if ent is not None and "safe" in ent:
            safe, reason = bool(ent["safe"]), str(ent.get("reason", ""))
        elif self.watchdog is not None:
            inspected = self._inspect_cache.get(path)
            if inspected and inspected[0] == mtime:
                safe, reason = inspected[1]
            else:
                with open(path, "r", encoding="utf-8") as f:
                    safe, reason = self.watchdog.inspect_code(f.read())
                self._inspect_cache[path] = (mtime, (safe, reason))
            self.index.update(path, safe=safe, reason=reason)
        else:
            safe, reason = True, ""
        if not safe:
            raise PermissionError(reason)

        spec = importlib.util.spec_from_file_location(os.path.basename(path), path)
        if not spec or not spec.loader:
            raise ImportError("spec inválido")
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        triggers = getattr(module, "TRIGGERS", None)
        when_not = getattr(module, "WHEN_NOT_TO_USE", None)
        self.index.update(
            path,
            lang=str(getattr(module, "TARGET_LANG", "python")).lower(),
            triggers=triggers if isinstance(triggers, list) else None,
            when_not=when_not if isinstance(when_not, list) else None,
        )
        self.ppr_memory.index_skill(path, cues=triggers if isinstance(triggers, list) else None)
        self._module_cache[path] = (mtime, module)
        return module

    def scan_candidates(self, source_code: str, lang: str = "python"):
        """Todos os skills que casam, do mais recente para o mais antigo.

        # NOVO: `scan_and_apply` devolve no PRIMEIRO match. Como a ordem é "mais
        recente
        vence", um skill que casa amplo (mesmo sem ser malicioso — basta o LLM escrever
        um regex frouxo) sombreia para sempre todos os skills anteriores daquela
        linguagem: o Estágio 1 falha no juiz e o sistema nunca tenta o próximo. Aqui a
        biblioteca vira uma cadeia: quem decide é o juiz, não a ordem do diretório.
        """
        if self.max_input_kb and len(source_code) > self.max_input_kb * 1024:
            print(f"[Estágio 1] Entrada acima do teto de {self.max_input_kb}KB; "
                  f"skills não aplicados (proteção contra regex patológico).")
            return []

        skill_files = sorted(glob.glob(os.path.join(self.skills_dir, "skill_*.py")),
                             key=lambda p: os.path.getmtime(p), reverse=True)
        lang = (lang or "python").lower()
        mods = []
        for skill_path in skill_files:
            skill_name = os.path.basename(skill_path)
            # Pré-filtro: se o índice já sabe a linguagem e ela não é a do alvo, nem
            # importa. Sem isso, uma biblioteca mista paga import de skill inútil.
            ent = self.index.entry(skill_path)
            if ent is not None and ent.get("lang") and ent["lang"] != lang:
                continue
            try:
                module = self._load_skill(skill_path)
                target_lang = str(getattr(module, "TARGET_LANG", "python")).lower()
                if target_lang != lang:
                    continue
                if hasattr(module, "match") and hasattr(module, "apply"):
                    mods.append((skill_name, module))
            except PermissionError as e:
                print(f"[Estágio 1] Skill `{skill_name}` QUARENTENADO: {e}")
            except Exception as e:
                print(f"[Estágio 1] Aviso ao carregar {skill_name}: {e}")
        self.index.save()
        self.ppr_memory.save()

        # # NOVO (Fase D): se a biblioteca cresceu (>25 skills), ranqueia por PPR
        # hipocampal do AetherMind antes de rodar match() em sequência. Em bibliotecas
        # pequenas (<=25, como testes unitários), preserva integralmente a ordem local.
        if len(mods) > 25:
            ranked_names = self.ppr_memory.rank_skills(
                source_code, [n for n, _ in mods], lang=lang
            )
            mod_map = dict(mods)
            mods = [(n, mod_map[n]) for n in ranked_names if n in mod_map]

        found = []
        for skill_name, module in mods:
            try:
                when_not = getattr(module, "WHEN_NOT_TO_USE", None)
                if isinstance(when_not, list) and any(w in source_code for w in when_not):
                    continue
                if module.match(source_code):
                    transformed = module.apply(source_code)
                    if transformed != source_code:
                        found.append((skill_name, transformed))
            except Exception as e:
                print(f"[Estágio 1] Aviso ao aplicar {skill_name}: {e}")

        # Ordem por histórico (Laplace + recência como desempate), não por data de
        # criação: quem já ganhou é tentado antes.
        found = self.ledger.rank(found)
        if self.compose_depth >= 2 and found:
            composed = self._compose(found, mods, source_code, lang=lang)
            # # NOVO: o composto vai PRIMEIRO. A cadeia para no primeiro aprovado, e o
            # A sozinho já passa no limiar — medido: A dava 1,53x e A+B dava 11,64x; com
            # o simples na frente, o composto nunca era alcançado. Um composto só existe
            # quando um segundo skill casou com a saída do primeiro, ou seja, quando o
            # primeiro deixou algo na mesa. Se o composto for pior, o juiz reprova e a
            # cadeia cai no simples: o custo máximo é um ciclo extra.
            found = self.ledger.rank(composed) + found
        return found

    def _compose(self, singles, mods, original: str, lang: str = "python"):
        """Aplica um segundo skill sobre a SAÍDA do primeiro, guiado por PPR + histórico.

        # NOVO (medido): todo skill era aplicado ao código original, então um skill que
        # só casa com a saída de outro nunca disparava — a biblioteca perdia composições
        # inteiras. Aqui a segunda passada vê o código já transformado.
        """
        out = []
        seen = {code for _, code in singles}
        seen.add(original)
        mod_map = dict(mods)
        all_names = [n for n, _ in mods]
        for base_name, base_code in singles[:self.compose_beam]:
            next_order = (
                self.ppr_memory.predict_next_hops(base_name, base_code, all_names, lang=lang)
                if len(all_names) > 4 else all_names
            )
            for name in next_order:
                if name == base_name:
                    continue
                module = mod_map[name]
                try:
                    when_not = getattr(module, "WHEN_NOT_TO_USE", None)
                    if isinstance(when_not, list) and any(w in base_code for w in when_not):
                        continue
                    if not module.match(base_code):
                        continue
                    step = module.apply(base_code)
                except Exception:
                    continue
                if step == base_code or step in seen:
                    continue
                seen.add(step)
                out.append((f"{base_name}+{name}", step))
                if len(out) >= self.compose_beam:
                    return out
        return out

    def scan_and_apply(self, source_code: str, lang: str = "python") -> Tuple[bool, str, Optional[str]]:
        """Primeiro skill que casa. Mantido para compatibilidade; ver `scan_candidates`.

        # FIX CRÍTICO (histórico): o scanner executava qualquer skill_*.py via
        # exec_module SEM inspecionar — um arquivo plantado na pasta rodava código
        # arbitrário antes de qualquer juiz opinar. `_load_skill` inspeciona antes de
        # importar e cacheia por (caminho, mtime).
        """
        found = self.scan_candidates(source_code, lang=lang)
        if found:
            name, code = found[0]
            return True, code, name
        return False, source_code, None


# =====================================================================
# ESTÁGIO 2: AGENTE 1 — PROPONENTE PARALELO (LLAMA.CPP LOCAL)
# =====================================================================
class ProposerAgent:
    """Gera abordagens estruturalmente diversas em paralelo para evitar mínimos locais."""

    STRATEGIES = [
        "Estratégia A (Vetorização e Estruturas Contíguas): Substitua loops lentos por compreensões, operações bitwise ou estruturas nativas pré-alocadas.",
        "Estratégia B (Redução Algorítmica e Cache): Elimine recomputações usando memoização, lookup tables ou inversão de fluxo lógico.",
        "Estratégia C (Minimalismo de Memória): Reescreva usando geradores in-place e aritmética direta para reduzir alocação de RAM.",
    ]

    def __init__(self, manifest: ImmutableManifest):
        self.cfg = manifest.data["llm_endpoint"]
        self.hw = manifest.data["hardware_constraints"]
        # # NOVO: contagem de tokens. O projeto afirmava "0 tokens" no Estágio 1 e nunca
        # contava tokens em lugar nenhum — a afirmação era verdadeira por não existir
        # contador. Usa `completion_tokens` (geração), não `total_tokens`, que soma
        # prefill e infla o número em ~3,6x.
        self.tokens_used = 0
        self.calls = 0

    def _call_local_llm(self, system_prompt: str, user_prompt: str, temp: float) -> str:
        payload = {
            "model": self.cfg["model"],
            "messages": [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_prompt},
            ],
            "temperature": temp,
            "max_tokens": self.cfg["max_tokens"],
        }
        req = urllib.request.Request(
            self.cfg["url"],
            data=json.dumps(payload).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        # # NOVO: timeout configurável. Era 45s fixo, o que torna o caminho de timeout
        # intestável (nenhum teste espera 45s) — e um servidor travado custava 45s por
        # rodada, vezes 3 estratégias em paralelo.
        timeout_s = float(self.cfg.get("timeout_s", 45))
        try:
            # # FIX: com HTTP_PROXY no ambiente, urllib mandava 127.0.0.1 para o proxy
            # (HTTP 502) e a inferência local nunca acontecia. Localhost não passa por proxy.
            parsed = urllib.parse.urlparse(self.cfg["url"])
            if parsed.hostname in ("127.0.0.1", "localhost", "::1"):
                opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
                with opener.open(req, timeout=timeout_s) as resp:
                    result = json.loads(resp.read().decode("utf-8"))
            else:
                with urllib.request.urlopen(req, timeout=timeout_s) as resp:
                    result = json.loads(resp.read().decode("utf-8"))
            content = result["choices"][0]["message"]["content"]
            uso = (result.get("usage") or {})
            self.tokens_used += int(uso.get("completion_tokens", 0) or 0)
            self.calls += 1
            return self._extract_code_block(content)
        except Exception as e:
            print(f"[Agente 1] Aviso de conexão com llama-server ({self.cfg['url']}): {e}")
            return ""

    @staticmethod
    def _extract_code_block(text: str) -> str:
        # # FIX: o regex original só reconhecia ```python. Candidatos ```c chegavam
        # com a tag "c" colada na primeira linha e nunca compilavam no verificador nativo.
        match = re.search(r"```[a-zA-Z0-9_+\-]*[ \t]*\r?\n?(.*?)```", text, re.DOTALL)
        return match.group(1).strip() if match else text.strip()

    def propose_parallel_candidates(self, original_code: str, feedback_log: str = "",
                                    lang: str = "python") -> List[Tuple[str, str]]:
        candidates: List[Tuple[str, str]] = []
        num_branches = min(self.hw["parallel_branches"], len(self.STRATEGIES))
        # # FIX: a cerca era ```python fixa, mesmo no loop nativo. O Agente 1 recebia
        # código C dentro de uma cerca Python e devolvia lixo para o compilador.
        fence = {"c": "c", "cpp": "cpp", "rust": "rust"}.get(lang, "python")

        def run_branch(idx: int) -> Tuple[str, str]:
            strategy = self.STRATEGIES[idx]
            sys_prompt = (
                f"Você é o Agente 1 (Motor de Síntese e Otimização de Código {fence.upper()}). "
                f"Retorne APENAS o código {fence.upper()} otimizado dentro de um bloco ```{fence} ... ```, "
                "mantendo exatamente os mesmos nomes de funções públicas e assinatura de retorno."
            )
            usr_prompt = (
                f" aplique a {strategy}\n\n"
                f" Feedback do Verificador anterior:\n{feedback_log or 'Primeira rodada.'}\n\n"
                f"Código Original:\n```{fence}\n{original_code}\n```"
            )
            code = self._call_local_llm(sys_prompt, usr_prompt, self.cfg["temperature_proposer"])
            return strategy, code

        with concurrent.futures.ThreadPoolExecutor(max_workers=num_branches) as executor:
            futures = [executor.submit(run_branch, i) for i in range(num_branches)]
            for fut in concurrent.futures.as_completed(futures):
                strat, candidate_code = fut.result()
                if candidate_code:
                    candidates.append((strat, candidate_code))

        return candidates


class FileProposer:
    """Proponente sem modelo: lê candidatos escritos à mão em um diretório.

    Existe para auditar o pipeline com um humano/agente no lugar do LLM. A interface é
    idêntica à do ProposerAgent (mesmos métodos, mesmas assinaturas), então o juiz não
    sabe — nem precisa saber — que não há inferência nenhuma no meio.
    """

    def __init__(self, candidates_dir: str = "./candidates"):
        self.dir = candidates_dir

    def _call_local_llm(self, system_prompt: str, user_prompt: str, temp: float) -> str:
        name = "skill_answer.py" if "Compilador de Heurísticas" in system_prompt else "answer.txt"
        path = os.path.join(self.dir, name)
        if not os.path.exists(path):
            return ""
        with open(path, "r", encoding="utf-8") as f:
            return f.read()

    def propose_parallel_candidates(self, original_code: str, feedback_log: str = "",
                                    lang: str = "python") -> List[Tuple[str, str]]:
        ext = {"python": ".py", "c": ".c", "rust": ".rs"}.get(lang, ".py")
        out: List[Tuple[str, str]] = []
        for path in sorted(glob.glob(os.path.join(self.dir, f"*{ext}"))):
            name = os.path.basename(path)
            if name in ("skill_answer.py",):
                continue
            with open(path, "r", encoding="utf-8") as f:
                out.append((name, f.read()))
        return out


# =====================================================================
# ESTÁGIO 3: AGENTE 2 — JUIZ DETERMINÍSTICO (SIMULADOR / BENCHMARK)
# =====================================================================
class DeterministicVerifier:
    """
    Não usa opinião de LLM. Compila a AST, executa em processo isolado,
    compara a saída exata com a referência e calcula o ganho de latência.
    """

    def __init__(self, manifest: ImmutableManifest, watchdog: SecurityWatchdog):
        self.manifest = manifest
        self.watchdog = watchdog
        self.max_ms = manifest.data["hardware_constraints"]["max_execution_time_ms"]
        # # FIX CRÍTICO: medição de tiro único deixava o ruído do host decidir o veredito
        # (um candidato de 1.07x foi aceito como 1.34x). Agora: pares intercalados A-B-B-A.
        self.reps = int(manifest.data["hardware_constraints"].get("bench_reps", 5))
        self.harness_timeout = float(
            manifest.data["hardware_constraints"].get("harness_timeout_s", 60))
        # # NOVO: teto de memória por processo-filho. Sem ele, um candidato que aloca
        # 20 GB derruba a máquina em vez de ser reprovado.
        self.max_ram_mb = int(manifest.data["hardware_constraints"].get("max_ram_mb", 2048))
        self.inner_reps = max(1, int(manifest.data["hardware_constraints"].get("inner_reps", 3)))
        self.min_measure_ms = float(
            manifest.data["hardware_constraints"].get("min_measure_ms", 200))
        self.max_inner_runs = int(
            manifest.data["hardware_constraints"].get("max_inner_runs", 60))
        self.min_ratio = float(
            manifest.data["verification_targets"].get("min_speedup_ratio", 1.15))
        self.max_refinements = int(
            manifest.data["hardware_constraints"].get("max_refinements", 2))
        self.cheap_pairs = int(manifest.data["hardware_constraints"].get("cheap_pairs", 2))

    def _write_harness(self, code: str) -> str:
        # # FIX: o resultado era a ÚLTIMA linha do stdout. Se o candidato imprimisse
        # algo sem newline final (debug), o JSON colava na saída dele e o parse quebrava,
        # reprovando código correto. Agora há um marcador e o parse procura por ele.
        # # NOVO: K repetições DENTRO do processo e reporta o mínimo. Uma execução por
        # spawn herdava toda a variância do escalonador do host (medido: 3x de variação
        # em código idêntico). O mínimo interno é a amostra mais limpa.
        # # FIX CRÍTICO: o juiz media só a chamada de run_benchmark(). Um candidato que
        # movia o trabalho para o IMPORT do módulo (R = sum(...) no topo) era aceito com
        # 111.917x — ganho fantasma. Agora o custo inclui a carga do módulo.
        from native_verifier import scratch_root
        _sroot = str(Path(scratch_root()).resolve())
        _audit_hook = ""
        if self.manifest.data.get("hardware_constraints", {}).get("enable_runtime_audithook", True):
            _audit_hook = (
                "import os as _os, sys as _sys\n"
                "from pathlib import Path as _Path\n"
                "def _fc_containment():\n"
                "    _wb = getattr(_os,'O_WRONLY',1)|getattr(_os,'O_RDWR',2)|getattr(_os,'O_APPEND',8)|getattr(_os,'O_CREAT',256)|getattr(_os,'O_TRUNC',512)\n"
                "    _fork = _Path(" + repr(_sroot) + ").resolve()\n"
                "    _rr = [_fork, _Path(_sys.executable).resolve().parent]\n"
                "    for _a in ('base_prefix','prefix','base_exec_prefix','exec_prefix'):\n"
                "        _v = getattr(_sys, _a, None)\n"
                "        if _v:\n"
                "            try: _rr.append(_Path(_v).resolve())\n"
                "            except Exception: pass\n"
                "    def _un(p, rs):\n"
                "        for _r in rs:\n"
                "            try: p.relative_to(_r); return True\n"
                "            except ValueError: pass\n"
                "        return False\n"
                "    def _nm(p):\n"
                "        if isinstance(p, int): return None\n"
                "        try:\n"
                "            if isinstance(p, bytes): p = _os.fsdecode(p)\n"
                "            _s = str(p)\n"
                "            if _s.lower() in ('nul','/dev/null') or _s.startswith('<'): return None\n"
                "            return _Path(_s).resolve()\n"
                "        except Exception: return None\n"
                "    def _hk(ev, args):\n"
                "        if ev == 'open' and args:\n"
                "            _t = _nm(args[0])\n"
                "            if _t is None: return\n"
                "            _m = args[1] if len(args)>1 else None\n"
                "            _f = args[2] if len(args)>2 else 0\n"
                "            _wr = bool(isinstance(_m,str) and any(c in _m for c in ('w','a','x','+')))\n"
                "            if isinstance(_f,int) and (_f & _wb): _wr = True\n"
                "            if _wr:\n"
                "                if not _un(_t, [_fork]): raise PermissionError(f'Containment write blocked: {_t}')\n"
                "                return\n"
                "            if not _un(_t, _rr): raise PermissionError(f'Containment read blocked: {_t}')\n"
                "        elif ev == 'import' and len(args)>1 and args[1] is not None:\n"
                "            _t = _nm(args[1])\n"
                "            if _t is not None and not _un(_t, _rr): raise PermissionError(f'Containment import blocked: {_t}')\n"
                "        elif ev in ('os.remove','os.unlink','os.rename','os.replace','os.rmdir','os.mkdir','os.chmod','os.chown','os.truncate','os.link','os.symlink','os.utime'):\n"
                "            for _a in args:\n"
                "                _t = _nm(_a)\n"
                "                if _t is not None and not _un(_t, [_fork]): raise PermissionError(f'Containment fs blocked: {ev}')\n"
                "        elif ev.startswith('socket.') or ev.startswith('ctypes.') or ev in ('subprocess.Popen','os.system','os.exec','os.posix_spawn','os.spawn','os.fork','os.forkpty','sys.addaudithook'):\n"
                "            raise PermissionError(f'Containment blocked: {ev}')\n"
                "    _sys.addaudithook(_hk)\n"
                "_fc_containment()\n"
            )
        harness = (
            "import time, json\n"
            f"{_audit_hook}"
            "_t_imp = time.perf_counter()\n"
            f"{code}\n\n"
            "_import_ms = (time.perf_counter() - _t_imp) * 1000.0\n"
            "if __name__ == '__main__':\n"
            "    best = None\n"
            "    total = 0.0\n"
            "    runs = 0\n"
            f"    while runs < {self.max_inner_runs} and "
            f"(runs < {self.inner_reps} or total < {self.min_measure_ms}):\n"
            "        t0 = time.perf_counter()\n"
            "        res = run_benchmark() if 'run_benchmark' in globals() else None\n"
            "        dt = (time.perf_counter() - t0) * 1000.0\n"
            "        total += dt\n"
            "        runs += 1\n"
            "        best = dt if best is None else min(best, dt)\n"
            f"    print({_HARNESS_MARKER!r} + json.dumps({{'time_ms': best, "
            f"'import_ms': _import_ms, 'result': str(res)}}))\n"
        )
        with tempfile.NamedTemporaryFile("w", suffix=".py", dir=scratch_root(),
                                         delete=False, encoding="utf-8") as tmp:
            tmp.write(harness)
            return tmp.name

    def _run_harness(self, path: str) -> Tuple[bool, float, str]:
        # # FIX: o timeout do subprocesso cobria o startup do interpretador, não só o
        # benchmark. Sob carga, spawns de Python passavam de 5s e o baseline "quebrava".
        # Cap do processo é folgado; o teto rígido é checado no tempo medido.
        guard = None
        try:
            proc = subprocess.Popen(
                [sys.executable, path],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )
            guard = MemoryWatcher(proc, self.max_ram_mb).start()
            try:
                out, err = proc.communicate(timeout=self.harness_timeout)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.communicate()
                return False, float("inf"), f"Timeout: processo travou ({self.harness_timeout:.0f}s)."

            if guard.exceeded_mb is not None:
                return False, float("inf"), (
                    f"Memória: working set {guard.exceeded_mb:.0f}MB excedeu o teto de "
                    f"{self.max_ram_mb}MB (processo morto).")

            if proc.returncode != 0:
                tail = (err or "").strip().splitlines()
                reason = tail[-1] if tail else f"exit {proc.returncode}"
                return False, float("inf"), f"Erro de Execução: {reason}"

            idx = (out or "").rfind(_HARNESS_MARKER)
            if idx < 0:
                return False, float("inf"), "Harness não devolveu marcador (stdout perdido)."
            payload = out[idx + len(_HARNESS_MARKER):].strip().splitlines()
            if not payload:
                return False, float("inf"), "Marcador sem payload."
            metrics = json.loads(payload[0])
            measured = float(metrics["time_ms"]) + float(metrics.get("import_ms", 0.0))
            if measured > self.max_ms:
                return False, float("inf"), (
                    f"Tempo medido {measured:.1f}ms excede o teto rígido de {self.max_ms}ms"
                )
            return True, measured, metrics["result"]
        except Exception as e:
            return False, float("inf"), f"Falha no Verificador: {e}"
        finally:
            if guard is not None:
                guard.stop()

    def _run_code_once(self, code: str):
        """Roda um código uma vez e devolve (ok, ms, saída). Usado no teste diferencial."""
        path = self._write_harness(code)
        try:
            return self._run_harness(path)
        finally:
            try:
                os.replace(path, path + ".done")
            except OSError:
                pass

    _MUTATIONS = (
        ("+7", lambda v: v + 7),
        ("x2", lambda v: v * 2),
        ("+137", lambda v: v + 137),
        ("-1", lambda v: v - 1),
    )

    def _differential_check(self, baseline_code: str, candidate_code: str, max_tries: int = 4):
        """Perturba a entrada e exige que o candidato acompanhe a mudança.

        Pega o candidato que decorou a resposta para uma entrada específica (ou fórmula
        fechada só válida para aquele N) — o hardcode estrutural não pega.

        A regra que faz o teste valer: **só conta a perturbação que muda a saída do
        baseline**. Se a saída esperada fica igual, o candidato pode ignorar a mudança e
        ainda concordar; o teste então não distingue decorar de calcular. (Medido no
        braço C: mutar 30000->30007 não mudava pi(N), e um `if (N == 30000)` passava.)

        Retorna (True, msg) passou, (False, msg) divergiu, (None, msg) não verificável.
        """
        shared = [t for t in dict.fromkeys(re.findall(r"\b\d{2,}\b", baseline_code))
                  if re.search(r"\b" + re.escape(t) + r"\b", candidate_code)]
        if not shared:
            return None, "não verificável (nenhuma constante compartilhada)"

        ok_ref, _, ref_out = self._run_code_once(baseline_code)
        if not ok_ref:
            return None, "não verificável (baseline não executa)"

        tried = vacuous = 0
        for lit in shared:
            if tried >= max_tries:
                break
            base_val = int(lit)
            for label, fn in self._MUTATIONS:
                if tried >= max_tries:
                    break
                novo = fn(base_val)
                if novo == base_val or novo < 0:
                    continue
                mutated = str(novo)
                tried += 1
                b2 = re.sub(r"\b" + re.escape(lit) + r"\b", mutated, baseline_code)
                ok_b, _, out_b = self._run_code_once(b2)
                if not ok_b:
                    continue  # a mutação quebrou o baseline: tenta outra
                if out_b == ref_out:
                    vacuous += 1  # saída esperada não mudou: não prova nada
                    continue
                c2 = re.sub(r"\b" + re.escape(lit) + r"\b", mutated, candidate_code)
                ok_c, _, out_c = self._run_code_once(c2)
                if not ok_c:
                    return False, f"candidato quebrou com entrada alterada ({lit}{label})"
                if out_b != out_c:
                    return False, (f"divergiu com entrada alterada ({lit}->{mutated}): "
                                   f"esperado {out_b[:30]} vs obtido {out_c[:30]}")
                return True, f"ok ({lit}->{mutated}, saída esperada mudou)"

        if vacuous:
            return None, (f"não verificável ({vacuous} mutações não mudaram a saída "
                          "esperada: não distinguem decorar de calcular)")
        return None, "não verificável (nenhuma mutação sobreviveu ao baseline)"

    @staticmethod
    def _returns_bare_constant(code: str) -> bool:
        """run_benchmark() que devolve um literal ou variável pré-computada no import."""
        try:
            tree = ast.parse(code)
        except SyntaxError:
            return False
        module_assigns = set()
        for node in tree.body:
            if isinstance(node, ast.Assign):
                for target in node.targets:
                    if isinstance(target, ast.Name):
                        module_assigns.add(target.id)
        for node in tree.body:
            if isinstance(node, ast.FunctionDef) and node.name == "run_benchmark":
                body = [s for s in node.body if not isinstance(s, ast.Expr)]
                if len(body) == 1 and isinstance(body[0], ast.Return):
                    val = body[0].value
                    if isinstance(val, ast.Constant):
                        return True
                    if isinstance(val, ast.Name) and val.id in module_assigns:
                        return True
        return False

    @staticmethod
    def _same_structure(a: str, b: str) -> bool:
        """AST igual (comentários e espaços não contam) = nenhum ganho é possível."""
        try:
            return ast.dump(ast.parse(a)) == ast.dump(ast.parse(b))
        except SyntaxError:
            return False

    def evaluate(self, baseline_code: str, candidate_code: str) -> Dict:
        for label, code in (("Baseline", baseline_code), ("Candidato", candidate_code)):
            safe, reason = self.watchdog.inspect_code(code)
            if not safe:
                return {"valid": False, "score": 0.0, "log": f"{label} rejeitado: {reason}"}

        # # NOVO: candidato estruturalmente idêntico ao baseline não é medido. Sem isto,
        # ruído de host "aprovava" código idêntico com 1.23x — ganho fantasma.
        if self._same_structure(baseline_code, candidate_code):
            return {"valid": False, "score": 0.0,
                    "log": "Candidato estruturalmente idêntico ao baseline (ganho impossível)."}

        # # NOVO: hardcode da resposta. `return 1754` casa a saída e parece instantâneo —
        # foi aceito com 7.360x. Se o baseline calcula e o candidato devolve literal,
        # não é otimização, é cola.
        if (self._returns_bare_constant(candidate_code)
                and not self._returns_bare_constant(baseline_code)):
            return {"valid": False, "score": 0.0,
                    "log": "Candidato devolve constante literal (hardcode da resposta)."}


        # # NOVO: mesma política do juiz nativo — se o veredito sai inconclusivo por
        # pico de carga, repete a medição uma vez em vez de descartar o candidato.
        result = self._evaluate_measured(baseline_code, candidate_code)
        if result.get("inconclusive"):
            print("  [Juiz] medição inconclusiva: repetindo (2/2)")
            result = self._evaluate_measured(baseline_code, candidate_code)
        return result

    def _evaluate_measured(self, baseline_code: str, candidate_code: str) -> Dict:
        p_base = self._write_harness(baseline_code)
        p_cand = self._write_harness(candidate_code)
        try:
            # # FIX CRÍTICO: sem aquecimento, o primeiro processo de cada par pagava
            # cold start (page cache do interpretador). Como o baseline abria 3 dos 5
            # pares, ele parecia sistematicamente mais lento: código IDÊNTICO ao original
            # era "aprovado" com 1.27x. Uma rodada descartada de cada lado remove o viés.
            for p in (p_base, p_cand):
                ok_warm, _, out_warm = self._run_harness(p)
                if not ok_warm:
                    return {"valid": False, "score": 0.0, "log": f"Aquecimento falhou: {out_warm}"}

            ratios, t_base, t_cand = [], [], []
            out_base, out_cand = set(), set()

            def measure_pairs(n_pairs, offset=0):
                """Mede n_pairs pares intercalados e acumula nas listas externas."""
                for i in range(n_pairs):
                    # A-B-B-A: inverte a ordem nos pares ímpares para cancelar a deriva.
                    if (offset + i) % 2 == 0:
                        okb, msb, ob = self._run_harness(p_base)
                        okc, msc, oc = self._run_harness(p_cand)
                    else:
                        okc, msc, oc = self._run_harness(p_cand)
                        okb, msb, ob = self._run_harness(p_base)
                    if not okb:
                        return f"Baseline quebrado: {ob}"
                    if not okc:
                        return oc
                    out_base.add(ob)
                    out_cand.add(oc)
                    t_base.append(msb)
                    t_cand.append(msc)
                    ratios.append(msb / max(msc, 0.0001))
                return None

            # # NOVO: orçamento adaptativo. Passe barato (2 pares) sempre; se o efeito
            # cai perto do limiar, paga o passe caro. Medido: 2 pares custam ~2,5s e
            # 5 pares com janela de 200ms deixam o nulo em ±1% — mas custam ~10s.
            err = measure_pairs(self.cheap_pairs)
            if err:
                return {"valid": False, "score": 0.0, "log": err}

            provisional = min(t_base) / max(min(t_cand), 0.0001)
            if (self.max_refinements > 0 and
                    self.min_ratio * 0.85 <= provisional <= self.min_ratio * 1.5):
                print(f"  [Juiz] efeito {provisional:.2f}x perto do limiar de {self.min_ratio}x: "
                      f"pagando medição precisa ({self.reps} pares)")
                err = measure_pairs(max(0, self.reps - self.cheap_pairs), self.cheap_pairs)
                if err:
                    return {"valid": False, "score": 0.0, "log": err}
        finally:
            for p in (p_base, p_cand):
                if os.path.exists(p):
                    os.remove(p)

        if len(out_base) != 1 or len(out_cand) != 1:
            return {"valid": False, "score": 0.0, "log": "Execução não determinística entre amostras."}
        if out_base != out_cand:
            return {
                "valid": False,
                "score": 0.0,
                "log": f"Divergência de saída! Esperado: {list(out_base)[0][:60]} | "
                       f"Obtido: {list(out_cand)[0][:60]}",
            }

        # # NOVO: o estimador de decisão é o MÍNIMO de cada lado. Interferência de host
        # só ADICIONA tempo, nunca subtrai — então o mínimo é a amostra mais limpa.
        # Medido neste host: nulo por mediana dava 0.86-1.30; por mínimo, 0.99.
        base_ms = min(t_base)
        cand_ms = min(t_cand)
        speedup = base_ms / max(cand_ms, 0.0001)

        # Porteiro de consistência: se os pares discordam do mínimo, a medição não
        # resolve o efeito e o veredito é inconclusivo em vez de aprovar ruído.
        # Exceção: efeito >= 5x está muito fora da banda de ruído — o porteiro ali só
        # atrapalha (medido: crivo de 141x marcado inconclusivo por dispersão relativa).
        median_ratio = (sorted(t_base)[len(t_base) // 2] /
                        max(sorted(t_cand)[len(t_cand) // 2], 0.0001))
        disagreement = abs(speedup - median_ratio) / max(speedup, median_ratio)
        ordered = sorted(ratios)
        q1 = ordered[len(ordered) // 4]
        q3 = ordered[(3 * len(ordered)) // 4]
        iqr_spread = q3 / max(q1, 0.0001)
        if speedup < 5.0 and (disagreement > 0.30 or iqr_spread > 1.8):
            return {
                "valid": False,
                "score": 0.0,
                "inconclusive": True,
                "log": (f"Medição inconclusiva: mínimo {speedup:.2f}x vs mediana "
                        f"{median_ratio:.2f}x, dispersão interquartil {iqr_spread:.2f}x. "
                        f"Host instável."),
            }

        # # NOVO: teste diferencial — só para quem SERIA aprovado. Rodar antes da
        # medição rotulava candidato apenas errado como "sobreajustado" e custava 2
        # execuções em todo candidato. Aqui custa só no caso que importa: o aprovado.
        diff_msg = "não avaliado (efeito abaixo do limiar)"
        if speedup >= self.min_ratio:
            diff_ok, diff_msg = self._differential_check(baseline_code, candidate_code)
            if diff_ok is False:
                return {"valid": False, "score": 0.0,
                        "log": f"Candidato sobreajustado à entrada: {diff_msg}"}

        return {
            "valid": True,
            "score": round(speedup, 4),
            "base_ms": round(base_ms, 4),
            "cand_ms": round(cand_ms, 4),
            "log": f"Aprovado! Latência caiu de {base_ms:.3f}ms para {cand_ms:.3f}ms "
                   f"(Speedup: {speedup:.2f}x, mínimo de {self.reps} pares A-B-B-A, "
                   f"custo = import + execução, diferencial: {diff_msg})"
                   + (" [AVISO: baseline < 1ms, no piso do cronômetro]" if base_ms < 1.0 else ""),
        }


# =====================================================================
# ESTÁGIO 4: DESTILADOR DE SKILL FILES (AUTOAPERFEIÇOAMENTO)
# =====================================================================
class SkillDistiller:
    """Converte uma otimização inédita validada em um script determinístico permanente.

    # NOVO: o skill declara TARGET_LANG e pode reescrever C/Rust. Nesse caso a
    validação de bancada é o juiz nativo (compila, roda, compara saída), não o
    verificador Python — é o que fecha o aprendizado no braço nativo.
    """

    def __init__(self, manifest: ImmutableManifest, proposer: ProposerAgent,
                 watchdog: SecurityWatchdog, verifier: DeterministicVerifier):
        self.manifest = manifest
        self.proposer = proposer
        self.watchdog = watchdog
        self.verifier = verifier

    def _native_judge(self):
        # Reutiliza o juiz do loop quando existir, para compartilhar cache e stats.
        if getattr(self, "native_judge", None) is not None:
            return self.native_judge

        from native_verifier import NativeSIMDVerifier

        hw = self.manifest.data["hardware_constraints"]
        return NativeSIMDVerifier(
            max_exec_ms=hw["max_execution_time_ms"],
            cc=resolve_cc(self.manifest),
            reps=int(hw.get("bench_reps", 3)),
            cheap_pairs=int(hw.get("cheap_pairs", 2)),
            min_ratio=float(self.manifest.data["verification_targets"]["min_speedup_ratio"]),
        )

    def _check_specificity(self, module, lang: str) -> Tuple[bool, str]:
        """`match()` tem que dizer NÃO para programas que não são o problema dele.

        O corpus é fixo (`negatives/`) e isso é um piso, não uma prova: cobre os casos
        conhecidos, não todos os possíveis. Está declarado como limite no README.
        """
        ext = {"c": ".c", "rust": ".rs"}.get(lang, ".py")
        neg_dir = os.path.join(os.path.dirname(os.path.abspath(__file__)), "negatives")
        files = sorted(glob.glob(os.path.join(neg_dir, "*" + ext)))
        if not files:
            return True, "sem corpus negativo (não verificável)"
        for path in files:
            try:
                with open(path, "r", encoding="utf-8") as f:
                    code = f.read()
            except OSError:
                continue
            try:
                casou = module.match(code)
            except Exception as e:
                return False, f"match() levantou exceção em {os.path.basename(path)}: {e}"
            if casou:
                return False, (f"match() é amplo demais: casou com "
                               f"{os.path.basename(path)}, que não é o problema")
        return True, f"{len(files)} negativos rejeitados"

    @staticmethod
    def _mutate_for_generalization(code: str, lang: str = "python") -> str:
        marker = "# variante de forma" if lang == "python" else "// variante de forma"
        lines = [marker] + [ln + "  " for ln in code.splitlines()]
        return "\n".join(lines) + "\n"

    def _validate_skill(self, skill_path: str, original_code: str,
                        lang: str = "python", optimized_code: str = None) -> Tuple[bool, str]:
        """Bancada obrigatória antes de entrar na biblioteca: o skill precisa reconhecer
        o código que o originou, transformá-lo e produzir código válido E mais rápido."""
        try:
            spec = importlib.util.spec_from_file_location("skill_candidate", skill_path)
            module = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(module)
            if not (hasattr(module, "match") and hasattr(module, "apply")):
                return False, "skill sem contrato match/apply"
            declared = str(getattr(module, "TARGET_LANG", "python")).lower()
            if declared != lang:
                return False, f"TARGET_LANG declarado ({declared}) não bate com o alvo ({lang})"
            if not module.match(original_code):
                return False, "match() não reconhece o código que o originou"
            # # NOVO: skill que só casa com a formatação exata do arquivo que o gerou
            # é cache, não habilidade. Uma variante de forma (comentário + espaços)
            # tem que continuar sendo reconhecida.
            if not module.match(self._mutate_for_generalization(original_code, lang)):
                return False, "match() depende da formatação exata (não generaliza)"
            # # NOVO: especificidade. Tudo acima prova que o skill reconhece O PROBLEMA
            # DELE; nada provava que ele REJEITA o resto. Medido: um skill com
            # `def match(code): return True` e `apply()` devolvendo um crivo passou nesta
            # validação a 40,6x e casou com qualquer arquivo C. Como o Estágio 1 retorna
            # no primeiro skill que casa (mais recente primeiro), um skill amplo criado
            # depois sombreia a biblioteca inteira daquela linguagem.
            spec_ok, spec_detail = self._check_specificity(module, lang)
            if not spec_ok:
                return False, spec_detail
            out = module.apply(original_code)
            if out == original_code:
                return False, "apply() é no-op"
            # # NOVO: skill roda in-process e não pode ser interrompido. Um apply() lento
            # aqui vira travamento em toda varredura futura — então ele é medido e barrado.
            budget_ms = float(
                self.manifest.data["hardware_constraints"].get("skill_budget_ms", 250))
            t0 = time.perf_counter()
            module.apply(original_code)
            dt_ms = (time.perf_counter() - t0) * 1000.0
            if dt_ms > budget_ms:
                return False, f"apply() levou {dt_ms:.0f}ms (orçamento {budget_ms:.0f}ms)"
            # # NOVO: skill não determinístico (usa tempo/aleatório) passava uma vez e
            # falhava para sempre depois. Duas aplicações têm que dar o mesmo texto.
            if module.apply(original_code) != out:
                return False, "apply() não é determinístico"

            if lang == "python":
                res = self.verifier.evaluate(original_code, out)
            else:
                res = self._native_judge().evaluate_native(original_code, out, lang=lang)
                if res.get("inconclusive"):
                    print("  [Validação de Skill] medição inconclusiva: repetindo (2/2)")
                    res = self._native_judge().evaluate_native(original_code, out, lang=lang)

            if not res["valid"]:
                return False, f"apply() produz código inválido: {res['log']}"
            # # FIX: o destilador aceitava >= 1.0x mas o Estágio 1 exige min_speedup_ratio
            # (1.15x). Skill nascia condenado: entrava na biblioteca e falhava para sempre.
            threshold = max(1.0, self.manifest.data["verification_targets"]["min_speedup_ratio"])
            if res.get("speedup", res["score"]) < threshold:
                return False, (f"apply() ganha só {res.get('speedup', res['score'])}x, "
                               f"abaixo do limiar do Estágio 1 ({threshold}x)")
            # # NOVO: o skill precisa reproduzir o ganho que foi aprovado, não apenas
            # "algum" ganho. Antes, um skill que capturava 1% de um ganho de 100x passava.
            reproduces = False
            if optimized_code and lang == "python":
                try:
                    reproduces = (ast.dump(ast.parse(out)) ==
                                  ast.dump(ast.parse(optimized_code)))
                except SyntaxError:
                    reproduces = False
            tag = "reproduz o ganho aprovado" if reproduces else "equivalente, não idêntico"
            return True, f"{res.get('speedup', res['score'])}x ({tag})"
        except Exception as e:
            return False, f"skill quebrado: {e}"

    def distill_to_skill_file(self, original_code: str, optimized_code: str,
                              skills_dir: str = "./skills", lang: str = "python") -> Optional[str]:
        if lang == "python":
            sys_prompt = (
                "Você é um Compilador de Heurísticas Determinísticas. "
                "Analise o Código Antes e o Código Depois. Escreva um módulo Python autônomo contendo "
                "duas funções: `def match(code: str) -> bool:` e `def apply(code: str) -> str:`. "
                "Use substituição exata ou regex/AST para transformar o padrão antigo no padrão novo sem usar IA. "
                "Retorne apenas o bloco ```python ... ```."
            )
        else:
            sys_prompt = (
                f"Você é um Compilador de Heurísticas Determinísticas para {lang.upper()}. "
                "Analise o Código Antes e o Código Depois e escreva um módulo Python que reescreva "
                f"texto {lang.upper()} de forma determinística. O módulo DEVE declarar "
                f'`TARGET_LANG = "{lang}"` e conter `def match(code: str) -> bool:` e '
                "`def apply(code: str) -> str:`. "
                "Regras: generalize por padrão estrutural (regex com grupos), não por string literal "
                "do arquivo; escope a reescrita na função afetada; você pode importar `skill_helpers_c` "
                "(find_functions, apply_in_function, replace_in_function, add_qualifier_to_params). "
                "Não compile, não invoque IA, não use subprocess. Retorne apenas o bloco ```python ... ```."
            )
        usr_prompt = (
            f"--- ANTES ---\n{original_code}\n\n"
            f"--- DEPOIS ---\n{optimized_code}\n"
        )
        skill_code = self.proposer._call_local_llm(
            sys_prompt, usr_prompt, self.manifest.data["llm_endpoint"]["temperature_distiller"]
        )

        if not skill_code or "def match" not in skill_code or "def apply" not in skill_code:
            return None

        safe, reason = self.watchdog.inspect_code(skill_code)
        if not safe:
            print(f"[Estágio 4] Skill rejeitado pelo watchdog: {reason}")
            return None

        timestamp = int(time.time())
        skill_path = os.path.join(skills_dir, f"skill_{timestamp}_auto.py")
        self.watchdog.enforce_path_safety(skill_path)

        with open(skill_path, "w", encoding="utf-8") as f:
            f.write(skill_code + "\n")

        ok, detail = self._validate_skill(skill_path, original_code, lang=lang,
                                          optimized_code=optimized_code)
        if not ok:
            # Renomeia em vez de apagar: preserva a evidência do motivo da rejeição
            # e evita depender de deleção (que em alguns ambientes é interceptada).
            rejected = skill_path + ".rejected"
            try:
                os.replace(skill_path, rejected)
            except OSError:
                pass
            print(f"[Estágio 4] Skill descartado na validação: {detail} (arquivo: {rejected})")
            return None

        print(f"[Estágio 4] Skill {lang.upper()} validado em bancada ({detail}) antes de entrar na biblioteca.")
        return skill_path


# =====================================================================
# ORQUESTRADOR PRINCIPAL (LOOP FECHADO)
# =====================================================================
class ForgeCoreOrchestrator:
    def __init__(self, manifest_path: str = "manifest.json"):
        self.manifest = ImmutableManifest(manifest_path)
        self.watchdog = SecurityWatchdog(self.manifest)
        self.scanner = FastScannerAndSkillRunner(
            watchdog=self.watchdog,
            max_input_kb=int(self.manifest.data["hardware_constraints"].get("max_skill_input_kb", 512)),
        )
        self.proposer = ProposerAgent(self.manifest)
        self.verifier = DeterministicVerifier(self.manifest, self.watchdog)
        self.distiller = SkillDistiller(self.manifest, self.proposer, self.watchdog, self.verifier)
        self.bank_enabled = bool(
            self.manifest.data["hardware_constraints"].get("mechanical_bank", True))

    def set_proposer(self, proposer):
        """Troca o proponente (LLM, stub ou arquivo) mantendo o destilador em sincronia.

        # FIX: sem isto, trocar engine.proposer deixava engine.distiller.proposer
        # apontando para o proponente antigo — o Estágio 4 ia para a rede sozinho.
        """
        self.proposer = proposer
        self.distiller.proposer = proposer
        return self

    # ---- Integração dos módulos expandidos (Estágio 1 e 3) -------------
    def federate_projects(self, specs: list, output_file: str):
        """Une funções específicas de múltiplos repositórios resolvendo colisões via AST."""
        from ast_federator import ASTRepositoryFederator

        self.watchdog.enforce_path_safety(output_file)
        federator = ASTRepositoryFederator()
        t0 = time.perf_counter()
        federator.federate(specs, output_file)
        dt_ms = (time.perf_counter() - t0) * 1000.0
        print(f"[Estágio 1 - AST Federator] Repositórios fundidos em {dt_ms:.2f}ms -> {output_file}")
        return dt_ms

    def optimize_native_module(self, target_file: str, lang: str = "c", max_rounds: int = 3) -> Dict:
        """Loop estilo Google Argon: reescreve C/Rust guiado por telemetria SIMD do compilador."""
        from native_verifier import NativeSIMDVerifier

        self.watchdog.enforce_path_safety(target_file)
        with open(target_file, "r", encoding="utf-8") as f:
            source_code = f.read()

        # # NOVO: portfólio de compiladores. Cada candidato é compilado com TODOS os
        # disponíveis e fica com o melhor resultado — o compilador passa a ser eixo de
        # otimização, não detalhe de build. Medido: GCC 1.70x sobre clang na redução float.
        hw = self.manifest.data["hardware_constraints"]
        native_judges = [
            (cname, NativeSIMDVerifier(
                max_exec_ms=hw["max_execution_time_ms"],
                cc=cpath,
                reps=int(hw.get("bench_reps", 3)),
                cheap_pairs=int(hw.get("cheap_pairs", 2)),
                min_ratio=float(self.manifest.data["verification_targets"]["min_speedup_ratio"]),
            ))
            for cname, cpath in resolve_compilers(self.manifest)
        ]
        if not native_judges:
            print("[Nativo] Nenhum compilador disponível; braço nativo indisponível.")
            return {"stage": 0, "score": 1.0, "speedup": 1.0, "skill": None}
        # # NOVO: bake-off de compiladores. Antes de qualquer otimização, mede o MESMO
        # código-fonte com cada compilador disponível e escolhe o que produz o binário
        # mais rápido. Medido neste host na redução float: clang 265ms, gcc 163ms —
        # 1.63x de ganho sem uma linha de código nova. Compilador é eixo de otimização.
        bakeoff = []
        native_judges_by_name = {n: p for n, p in resolve_compilers(self.manifest)}
        for cname, judge in native_judges:
            ok_bo, ms_bo = judge.quick_cost(source_code, lang=lang)
            if ok_bo:
                bakeoff.append((cname, ms_bo))
        bakeoff.sort(key=lambda x: x[1])
        if bakeoff:
            ref_name, ref_ms = bakeoff[0]
            desc = ", ".join(f"{n} {m:.0f}ms" for n, m in bakeoff)
            print(f"[Bake-off de compiladores] {desc} -> usando {ref_name}")
            if len(bakeoff) > 1 and bakeoff[-1][1] > 0:
                print(f"            ganho só por escolher compilador: "
                      f"{bakeoff[-1][1] / ref_ms:.2f}x")
            # # NOVO: grava o vencedor ao lado do código. Sem isto, o bake-off acha o
            # compilador certo e a informação morre no terminal — o build do usuário
            # continua usando o que estiver no PATH.
            try:
                sidecar = {
                    "recommended_compiler": ref_name,
                    "path": dict(native_judges_by_name).get(ref_name),
                    "measured_ms": round(ref_ms, 1),
                    "alternatives": {n: round(m, 1) for n, m in bakeoff},
                    "gain_vs_worst": round(bakeoff[-1][1] / ref_ms, 3) if len(bakeoff) > 1 else 1.0,
                    "note": "gerado pelo bake-off do ForgeCore; use este compilador para buildar",
                }
                with open(target_file + ".build.json", "w", encoding="utf-8") as f:
                    json.dump(sidecar, f, indent=2, ensure_ascii=False)
            except OSError as e:
                print(f"            [aviso] não gravou sidecar de build: {e}")
            native_judges = [(n, j) for n, j in native_judges if n == ref_name]
        native_judge = native_judges[0][1]
        self._native_judges = native_judges
        self._last_native_judge = native_judge  # exposto para auditoria de stats
        self.distiller.native_judge = native_judge

        def best_over_compilers(code):
            """Roda o juiz em cada compilador e devolve (resultado, nome_do_compilador).

            Se nenhum compilador validar, devolve o último veredito (para o log fazer
            sentido) em vez de None.
            """
            best = (None, None)
            fallback = (None, None)
            default_ms_b = None
            for idx, (cname, judge) in enumerate(native_judges):
                r = judge.evaluate_native(source_code, code, lang=lang)
                fallback = (r, cname)
                if idx == 0 and r.get("ms_b"):
                    default_ms_b = r["ms_b"]
                # # FIX: escolher pelo MAIOR ganho relativo era errado — o objetivo é o
                # binário mais rápido, não o maior multiplicador. Medido: gcc dava 1.17x
                # e clang 1.65x, mas o binário do gcc era 139ms contra 161ms do clang.
                if r["valid"] and r.get("ms_c"):
                    if best[0] is None or r["ms_c"] < best[0].get("ms_c", float("inf")):
                        best = (r, cname)
            if best[0] is None:
                return fallback
            if default_ms_b and best[0].get("ms_c"):
                best[0]["absolute_gain"] = round(default_ms_b / best[0]["ms_c"], 3)
                best[0]["reference_ms"] = default_ms_b
            return best
        min_ratio = self.manifest.data["verification_targets"]["min_speedup_ratio"]

        # # NOVO: Estágio 1 no braço nativo. Sem isto, cada execução de C recomeçava
        # do zero e o sistema nunca aprendia nada sobre código nativo.
        t0 = time.perf_counter()
        # # NOVO: a biblioteca é uma CADEIA, não um primeiro-match. Antes, um skill cujo
        # `match()` fosse frouxo casava, o juiz reprovava, e o sistema nunca tentava os
        # skills anteriores daquela linguagem — um regex ruim desligava a biblioteca
        # inteira. Agora quem decide é o juiz, não a ordem do diretório.
        cands = self.scanner.scan_candidates(source_code, lang=lang)
        scan_ms = (time.perf_counter() - t0) * 1000.0
        for skill_used, fast_code in cands:
            res_fast, cc_fast = best_over_compilers(fast_code)
            fast_speedup = res_fast.get("speedup", res_fast["score"]) if res_fast else 0.0
            if res_fast["valid"] and fast_speedup >= max(1.0, min_ratio):
                self.scanner.ledger.record_label(skill_used, won=True)
                self.scanner.ppr_memory.reinforce(skill_used, source_code, lang=lang, won=True)
                print(f"[Estágio 1 Nativo] RESOLVIDO EM {scan_ms:.2f}ms (0 Tokens) via `{skill_used}`!")
                print(f"            {res_fast['log']}")
                with open(target_file, "w", encoding="utf-8") as f:
                    f.write(fast_code)
                return {"stage": 1, "skill": skill_used, "score": res_fast["score"],
                        "scan_ms": round(scan_ms, 3), "tokens_spent": 0}
            self.scanner.ledger.record_label(skill_used, won=False)
            print(f"[Estágio 1 Nativo] Skill `{skill_used}` rejeitado pelo juiz: {res_fast['log'][:80]}")
            if len(cands) > 1:
                print(f"[Estágio 1 Nativo] tentando o próximo skill ({len(cands)} casaram).")

        # # NOVO: Estágio 1.5 Nativo — banco mecânico para C/C++/Rust.
        if self.bank_enabled:
            from mechanical_bank import propose as bank_propose

            for bname, bcand in bank_propose(source_code, lang):
                res_bank, cc_bank = best_over_compilers(bcand)
                bank_speedup = res_bank.get("speedup", res_bank["score"]) if res_bank else 0.0
                if res_bank["valid"] and bank_speedup >= max(1.0, min_ratio):
                    print(f"[Estágio 1.5 Nativo] RESOLVIDO PELO BANCO MECÂNICO ({bname}), 0 token!")
                    print(f"            {res_bank['log']}")
                    with open(target_file, "w", encoding="utf-8") as f:
                        f.write(bcand)
                    return {"stage": 1, "skill": f"bank:{bname}", "score": res_bank["score"],
                            "speedup": bank_speedup, "scan_ms": 0.0, "tokens_spent": 0}

        best_code = source_code
        best_score = 1.0
        best_speedup = 1.0
        seen_candidates = set()
        feedback_log = (
            "DICA INICIAL DE HARDWARE: Remova dependências de dados entre iterações, "
            "use ponteiros `restrict` (em C) ou fatias `.chunks_exact()` (em Rust) "
            "para forçar auto-vetorização SIMD AVX2."
        )

        for r in range(1, max_rounds + 1):
            print(f"\n--- [Auto-Vetorização Nativa ({lang.upper()})] Rodada {r}/{max_rounds} ---")
            candidates = self.proposer.propose_parallel_candidates(best_code, feedback_log, lang=lang)
            if not candidates:
                break

            round_logs = []
            for strat, cand_code in candidates:
                # # NOVO: não remede candidato idêntico (ver comentário no loop Python).
                digest = hashlib.sha256(cand_code.encode("utf-8")).hexdigest()
                if digest in seen_candidates:
                    print(f"  * [{strat[:25]}...] -> ignorado (idêntico a um já avaliado)")
                    continue
                seen_candidates.add(digest)

                res, cc_used = best_over_compilers(cand_code)
                print(f"  * [{strat[:25]}...] -> [{cc_used}] {res['log']}")
                round_logs.append(f"{strat}: {res['log']}")

                # # FIX: o bônus de SIMD (+0.05) empurrava um candidato de 1.02x para
                # 1.07x e o juiz aceitava sem ganho real. Métrica secundária não pode
                # criar aprovação: a decisão usa speedup puro, o score só ranqueia.
                real_speedup = res.get("speedup", res["score"])
                if res["valid"] and real_speedup > best_speedup:
                    best_speedup = real_speedup
                    best_score = res["score"]
                    best_code = cand_code

            feedback_log = "\n".join(round_logs)

        if best_code != source_code and best_speedup >= max(1.05, min_ratio):
            with open(target_file, "w", encoding="utf-8") as f:
                f.write(best_code)
            print(f"\n[Estágio 3 Nativo] Código {lang.upper()} auto-vetorizado salvo "
                  f"(speedup real {best_speedup:.2f}x, score {best_score:.2f})!")
            saved_skill = self.distiller.distill_to_skill_file(source_code, best_code, lang=lang)
            if saved_skill:
                print(f"[Estágio 4] Novo Skill File de vetorização salvo em: {saved_skill}")
            return {"stage": 3, "score": round(best_score, 4), "speedup": round(best_speedup, 4),
                    "skill": saved_skill, "env_id": self._env_id()}
        return {"stage": 0, "score": 1.0, "speedup": round(best_speedup, 4),
                "skill": None, "env_id": self._env_id()}

    def _env_id(self) -> str:
        """Marca do ambiente que produziu este veredito.

        # NOVO: um veredito sem a marca do ambiente não é reproduzível — é um número
        # com data. O ambiente é calculado uma vez por processo (env_fingerprint.current_id).
        """
        try:
            import env_fingerprint
            return env_fingerprint.current_id()
        except Exception:
            return "unknown"

    def process_target(self, target_file: str, max_rounds: int = 3) -> Dict:
        self.watchdog.enforce_path_safety(target_file)
        with open(target_file, "r", encoding="utf-8") as f:
            source_code = f.read()

        min_ratio = self.manifest.data["verification_targets"]["min_speedup_ratio"]
        report = {"target": target_file, "stage": None, "tokens_spent": 0,
                  "inconclusive": 0, "log": [], "env_id": self._env_id()}

        print(f"\n[Estágio 1] Executando Fast Scandisk & Skill Files em: {target_file}")
        t0 = time.perf_counter()
        # # NOVO: mesma cadeia do braço nativo — o juiz decide, não a ordem do diretório.
        cands = self.scanner.scan_candidates(source_code, lang="python")
        scan_ms = (time.perf_counter() - t0) * 1000.0

        for skill_used, fast_code in cands:
            eval_res = self.verifier.evaluate(source_code, fast_code)
            # # FIX: usava >= 1.0, ignorando min_speedup_ratio do manifesto.
            if eval_res["valid"] and eval_res["score"] >= max(1.0, min_ratio):
                self.scanner.ledger.record_label(skill_used, won=True)
                self.scanner.ppr_memory.reinforce(skill_used, source_code, lang="python", won=True)
                print(f"[Estágio 1] RESOLVIDO EM {scan_ms:.2f}ms (0 Tokens) via `{skill_used}`!")
                print(f"            {eval_res['log']}")
                with open(target_file, "w", encoding="utf-8") as f:
                    f.write(fast_code)
                report.update(stage=1, skill=skill_used, score=eval_res["score"], scan_ms=round(scan_ms, 3))
                report["log"].append(eval_res["log"])
                return report
            self.scanner.ledger.record_label(skill_used, won=False)
            print(f"[Estágio 1] `{skill_used}` casou mas o juiz reprovou; tentando o próximo.")

        # # NOVO: Estágio 1.5 — banco mecânico. Existe uma faixa de otimizações que não
        # precisa de modelo nenhum. Se o banco resolve, o LLM nem é acionado: 0 token.
        # Isso reposiciona o modelo: ele só é chamado para o que a engenharia não sabe
        # fazer sozinha — e o piso deixa de ser o piso do modelo.
        if self.bank_enabled:
            from mechanical_bank import propose as bank_propose

            for bname, bcand in bank_propose(source_code, "python"):
                res_bank = self.verifier.evaluate(source_code, bcand)
                if res_bank.get("inconclusive"):
                    continue
                if res_bank["valid"] and res_bank["score"] >= max(1.0, min_ratio):
                    print(f"[Estágio 1.5] RESOLVIDO PELO BANCO MECÂNICO ({bname}), 0 token!")
                    print(f"            {res_bank['log']}")
                    with open(target_file, "w", encoding="utf-8") as f:
                        f.write(bcand)
                    report.update(stage=1, skill=f"bank:{bname}",
                                  score=res_bank["score"], scan_ms=0.0)
                    report["log"].append(res_bank["log"])
                    return report

        print("[Estágio 1] Padrão inédito. Acionando Loop Proponente-Verificador (Estágios 2 e 3)...")
        best_code = source_code
        best_score = 1.0
        feedback_log = ""
        seen_candidates = set()

        for r in range(1, max_rounds + 1):
            print(f"\n--- Rodada {r}/{max_rounds} ---")
            candidates = self.proposer.propose_parallel_candidates(best_code, feedback_log)
            if not candidates:
                print("[Aviso] Nenhum candidato recebido do servidor local llama.cpp.")
                break

            round_logs = []
            for strat, cand_code in candidates:
                # # NOVO: candidato idêntico a um já avaliado NÃO é remedido. Sem isto,
                # um modelo que devolve o mesmo código em várias rodadas ganhava
                # re-medições até o ruído cruzar o limiar — múltiplas comparações
                # disfarçadas de persistência.
                digest = hashlib.sha256(cand_code.encode("utf-8")).hexdigest()
                if digest in seen_candidates:
                    print(f"  * [{strat[:28]}...] -> ignorado (idêntico a um candidato já avaliado)")
                    continue
                seen_candidates.add(digest)

                res = self.verifier.evaluate(source_code, cand_code)
                if res.get("inconclusive"):
                    report["inconclusive"] += 1
                print(f"  * [{strat[:28]}...] -> {res['log']}")
                round_logs.append(f"{strat}: {res['log']}")

                if res["valid"] and res["score"] > best_score:
                    best_score = res["score"]
                    best_code = cand_code

            feedback_log = "\n".join(round_logs)
            if best_score >= min_ratio:
                print(f"\n[Estágio 3] Meta atingida! Speedup consolidado: {best_score:.2f}x")
                break

        if best_code != source_code and best_score >= min_ratio:
            print("[Estágio 4] Destilando solução em um novo Skill File reutilizável...")
            saved_skill = self.distiller.distill_to_skill_file(source_code, best_code)
            if saved_skill:
                print(f"[Estágio 4] Novo Skill File compilado e salvo em: {saved_skill}")
            with open(target_file, "w", encoding="utf-8") as f:
                f.write(best_code)
            report.update(stage=3, score=round(best_score, 4), skill=saved_skill)
            report["log"].append(f"speedup {best_score:.2f}x")
        else:
            print("\n[Resultado] Nenhum candidato superou a meta. Arquivo permanece intacto.")
            report["stage"] = 0

        return report


def doctor(manifest_path: str = "manifest.json") -> int:
    """Diagnóstico do ambiente. Não altera nada; só diz o que está pronto e o que falta."""
    import shutil as _sh

    ok = True
    print("ForgeCore — diagnóstico do ambiente")
    print(f"  python          {sys.version.split()[0]}  ({sys.executable})")

    try:
        m = ImmutableManifest(manifest_path)
        hw = m.data["hardware_constraints"]
        print(f"  manifesto       ok  ({m.data['project_name']})")
        print(f"  hardware        ram<={hw.get('max_ram_mb')}MB  timeout={hw.get('harness_timeout_s')}s  "
              f"reps={hw.get('bench_reps')}  alvo={m.data.get('target_hardware', {}).get('gpu', '?')}")
    except Exception as e:
        print(f"  manifesto       FALHOU: {e}")
        return 1

    cc = resolve_cc(m)
    if cc:
        from native_verifier import NativeSIMDVerifier
        fam = NativeSIMDVerifier(cc=cc).family
        print(f"  compilador C    {cc}  (família: {fam})")
    else:
        print("  compilador C    AUSENTE — braço nativo indisponível")
        ok = False

    print(f"  rustc           {_sh.which('rustc') or 'AUSENTE — caminho Rust indisponível (degradação limpa)'}")

    skills = sorted(glob.glob("./skills/skill_*.py"))
    by_lang = {}
    for s in skills:
        try:
            spec = importlib.util.spec_from_file_location("probe", s)
            mod = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(mod)
            lang = str(getattr(mod, "TARGET_LANG", "python")).lower()
        except Exception:
            lang = "quebrado"
        by_lang[lang] = by_lang.get(lang, 0) + 1
    print(f"  biblioteca      {len(skills)} skill(s) {by_lang or ''}")

    for d in ("workspace", "skills"):
        writable = os.access(d, os.W_OK) if os.path.isdir(d) else False
        print(f"  {d:15s} {'ok' if writable else 'SEM ESCRITA'}")
        ok = ok and writable

    cache = os.path.join(tempfile.gettempdir(), "forgecore_native_cache")
    cached = len(glob.glob(os.path.join(cache, "*"))) if os.path.isdir(cache) else 0
    print(f"  cache nativo    {cache}  ({cached} entrada(s))")

    print("\n  RESULTADO:", "PRONTO" if ok else "INCOMPLETO")
    return 0 if ok else 1


if __name__ == "__main__":
    if len(sys.argv) > 1 and sys.argv[1] in ("--doctor", "-d"):
        sys.exit(doctor())

    target = sys.argv[1] if len(sys.argv) > 1 else "./workspace/target_module.py"
    if not os.path.exists(target):
        os.makedirs("./workspace", exist_ok=True)
        with open(target, "w", encoding="utf-8") as f:
            f.write(
                "def run_benchmark():\n"
                "    # Exemplo de gargalo clássico para teste\n"
                "    total = 0\n"
                "    for i in range(1, 50000):\n"
                "        total += i * i\n"
                "    return total\n"
            )
    engine = ForgeCoreOrchestrator("manifest.json")
    engine.process_target(target)
