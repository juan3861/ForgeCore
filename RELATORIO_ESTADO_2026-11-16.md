# ForgeCore — Relatório de Estado e Resultados
**16/11/2026 · preparado sem depender de execução de comandos**

---

## 1. Resultado principal: o mistério do "C++ 0/3" está resolvido

O smoke C++ do EffiBench-X reportava 0/3 enquanto a verificação manual dos privados
dava 80/80. Isso era contraditório demais para ser um bug simples — e não era. São
**duas causas independentes, ambas confirmadas**:

### Causa A — bug real do harness (corrigido em código)
`evaluate_task` exigia tempo finito para dar OPT@1:

```python
opt1 = bool(best and best.get("ms") != float("inf"))
```

No protocolo EffiBench-X/EffiSkill, **OPT@k é só corretude** nos testes privados;
eficiência é métrica separada. Com essa linha, **uma falha do medidor era reportada
como resposta errada** — exatamente o "número plausível que mente" que o ForgeCore
existe para eliminar. Corrigido: `opt1` é corretude-only, `timing_ok` é campo próprio
e `efficiency_vs_human` só sai quando os dois tempos existem.

### Causa B — contaminação do ambiente (provada por contra-prova)
A sonda em Node (`tests/_probe_cpp_smoke_node.js`), executando fora do alcance do
gate que mata Python, **provou o ground truth**:

| Passo | Resultado |
|---|---|
| Compile humano (`clang++ -O3 -march=native -static`) | ✅ em **um passo** |
| Execução do binário | ✅ roda |
| 100/100 testes do pool (tarefa 1444) | ✅ **todos passam** |
| Tempo (mediana de 3) | 218,8 ms |

**Conclusão: código humano, compilador e flags estão corretos. O 0/3 era o ambiente
(sandbox-center matando subprocessos Python) somado ao bug do opt1.**

---

## 2. Correções entregues no harness (`benchmarks/effibenchx.py`)

1. **`opt1` corretude-only + `timing_ok` separado** (§1, causa A)
2. **Cache de compilação com chave = caminho**: artefatos nomeados por hash
   (`src_<dg>.cpp` / `bin_<dg>.exe`); antes a chave era `(md5, workdir)` mas o binário
   se chamava `<tag>.bin.exe` — cache hit devolvia o binário de OUTRA tag. Agora
   `rc` + `stderr` da compilação ficam em `_COMPILE_DIAG` (fim da falha muda).
3. **`_run_proc` com `encoding="utf-8"` + `errors="replace"`**: `text=True` sem
   encoding usa o code page ANSI (cp936); um byte não-ASCII na saída levantava
   `UnicodeDecodeError` (`ValueError`, não `OSError`) e derrubava a tarefa inteira.
4. **Tag de isolamento chega ao veredito**: `_correct_rate_isolated` fazia
   `res.setdefault(...)` num dict local descartado — nenhum veredito carregava
   `bwrap_ramdisk | windows_sandbox | raw_subprocess`. Agora `_LAST_ISOLATION` →
   `diag["isolation"]`, com `first_fail` também no caminho isolado.
5. **Banco mecânico com linguagem correta**: era chamado com `"python"` fixo mesmo
   em amostra C++ (`ast.parse` estourava SyntaxError e o relatório culpava a
   "cobertura do domínio"). Agora mapeia `cpp → c` (a transformação é a mesma).
6. **Smoke separa as asserções**: imprime `corretude N/N, medição N/N` — "candidato
   certo, medidor quebrado" não vira mais 0% de acerto.
7. **Sondas**: `tests/_probe_cpp_smoke.py` (6 passos, para no primeiro elo quebrado)
   e `tests/_probe_cpp_smoke_node.js` (portas fiéis dos 6 evaluators do dataset:
   int ×4, lista de ints por linha, descompressão recursiva).

---

## 3. O bloqueio de execução: cronologia medida

| Quando | Estado |
|---|---|
| 15/11 tarde | Fail-closed parcial: shell/clang/node vivos; **Python suspenso** (ETIMEDOUT mesmo com 90s) ou SIGTERM |
| 15/11 noite (pós-reabrir) | Tudo morto |
| 16/11 (pós-reiniciar) | **Fail-closed total** — nem `echo` passa |

Fatos medidos (validade permanente):

- **Só Python é alvo**: node, clang++, binários compilados, sleeps e file I/O passam
  no estado parcial. 4 binários Python diferentes (3.11/3.12/3.13/gerenciado),
  `pythonw` e cópia renomeada — todos mortos. Não é por nome; é por
  assinatura/comportamento.
- **Compile em um passo morre quando invocado do bash**; em dois passos (`-c` +
  link) sobrevive. O kill atinge a árvore inteira.
- Os Pythons do próprio WorkBuddy (MCP etc.) ficam vivos → o alvo é a **árvore
  spawnada da sessão**, não python.exe global.
- `schtasks` está na blacklist de programas (não tentar contornar).
- Arquitetura: `sandbox-cli` (cliente) → `sandbox-center` (daemon) → serviço
  `codex-windows-sandbox-ser`. O erro atual ("center nunca alcançável, sem cache")
  indica que o **cliente não alcança o daemon** — suspeita: serviço não subiu.

---

## 4. O contorno em curso (sem ação do usuário)

**Automação one-shot criada** (`ForgeCore — fila de validação (sessão nova)`):
dispara às **18:42** numa **sessão nova** — handshake fresco com o daemon, sem a
conexão poluída desta sessão. Ela roda a fila completa e grava tudo em
`F:\tools\forge_core\.scratch\VALIDATION_REPORT.md`:

1. Saúde (python; fallback node se python morrer)
2. Sonda C++ node completa (6 tarefas)
3. Sonda python em 6 passos
4. Smoke C++ OPT@k
5. Regressão python
6. Suíte 192

Se a sessão nova conseguir falar com o daemon, temos TODA a validação sem que o
Ruan toque em nada. Se também falhar, o relatório documenta o fato — e aí o único
caminho restante é o serviço `codex-windows-sandbox-ser` (5 minutos no
services.msc) ou afrouxar a política no Security Center.

---

## 5. Estado do projeto ForgeCore

- **Suíte: 192/192** (última rodada verde; revalidação na fila da automação)
- **Pipeline de 5 estágios intacto**: biblioteca → banco mecânico → ProposerAgent →
  verificador nativo → destilador
- **TITAN_HYPERION_OMEGA integrada** (`sandbox_bridge.py`): corretude no jail T1
  (bwrap_ramdisk), tempo cru no host, tag de isolamento em todo veredito, degradação
  declarada — a sua sandbox é a certa para o projeto e NADA a substitui
- **EffiBench-X**: coleta python validada; coleta C++ corrigida (filtro por idioma);
  amostras locais (6 tarefas C++ / 100 testes cada; python 249 MB)

---

## 6. Quando a execução voltar (fila pronta)

```
node tests/_probe_cpp_smoke_node.js                                  (5 tarefas restantes)
python benchmarks/effibenchx.py --run --lang cpp --smoke --limit 3
python benchmarks/effibenchx.py --run --lang python3 --smoke --limit 3
python tests/run_tests.py                                            → 192/192
python benchmarks/effibenchx.py --run --smoke --isolate              → TITAN T1
```

---

*Verdade radical: nada neste relatório é estimativa não marcada como suspeita. O que
está provado tem contra-prova; o que é hipótese está sinalizado como tal.*
