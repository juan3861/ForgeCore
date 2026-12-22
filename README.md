# ForgeCore

Motor autônomo local de reescrita e otimização de código com loop fechado entre
**proponente** e **verificador determinístico**. Não usa opinião de LLM para decidir
nada: quem aprova é compilador, cronômetro e comparação de saída.

Zero dependências externas. Só stdlib do Python (`ast`, `subprocess`, `json`,
`urllib`, `ctypes`).

## Como rodar

```bash
python orchestrator.py --doctor          # diagnóstico do ambiente
python orchestrator.py                   # processa ./workspace/target_module.py
python tests/run_tests.py                # bancada completa (192 verificações)
python tests/agent_in_the_loop.py        # auditoria com proponente humano
python tests/model_ladder.py             # escada de modelos 0.5B → fronteira (Python)
python tests/c_model_ladder.py           # a mesma escada no caminho nativo (C)
python tests/_probe_library_transfer.py  # prova de que o degrau fraco herda o forte
python tests/hunt_false_accepts.py       # campanha adversarial (taxa de falso aceite)
python tests/bench_library_scale.py      # varredura do Estágio 1 com N skills
python tests/check_environment.py        # impressão digital do ambiente + deriva
python tests/model_ladder_real.py --dry  # escada real contra stub (sem modelo)
```

O `--doctor` responde: python, manifesto, compilador C, rustc, biblioteca de skills,
permissões de escrita e cache. Se disser `PRONTO`, o ambiente está completo.

## As cinco etapas

| Etapa | Arquivo | O que faz | Custo |
|---|---|---|---|
| 0 | `manifest.json` + `SecurityWatchdog` | Fonte da verdade imutável. Inspeciona todo código por AST antes de executar e mata o processo fora do sandbox. | — |
| 1 | `FastScannerAndSkillRunner` | Aplica skill files já aprendidos. | 0 tokens, ~2 ms |
| 1.5 | `mechanical_bank` | Reescritas determinísticas seguras. Se resolve, o LLM nem é chamado. | 0 tokens |
| 1.6 | bake-off de compiladores | Compila o mesmo fonte com cada compilador e escolhe o que produz o binário mais rápido. | 0 tokens |
| 2 | `ProposerAgent` | 2–3 variantes estruturais em paralelo via llama-server. | 1 chamada de LLM |
| 3 | `DeterministicVerifier` / `NativeSIMDVerifier` | Compila, executa, compara saída exata e mede latência em pares A-B-B-A. | 0 tokens |
| 4 | `SkillDistiller` | Converte o ganho aprovado em skill determinístico permanente. | 1 chamada de LLM |

O ciclo: problema inédito → LLM propõe → juiz mede → se ganhar, vira skill → a próxima
vez custa zero token.

## Banco mecânico (Estágio 1.5)

Existe uma faixa de otimizações que não precisa de modelo nenhum. O banco propõe
reescritas determinísticas por AST e o juiz decide — nada é aplicado direto.

Regra do banco: **só propõe o que a medição sustenta**. Em CPython 3.13:

| Transformação | Ganho medido | Estado |
|---|---|---|
| `acc += x` sobre iterável → `sum(iterável)` | 1,82x | ligada |
| `acc += expr` → `sum(genexp)` | 0,94x (pessimização) | não proposta |
| `out.append(x)` → compreensão de lista | 1,10x (abaixo do limiar) | desligada |

Isso importa porque **o conselho clássico de Python envelheceu**: o interpretador 3.13
já especializa `list.append` e o laço com `+=`. O que ainda paga é empurrar o trabalho
para C (`sum()`). O banco é onde esse conhecimento fica registrado com número, não com fé.

## Portfólio de compiladores (Estágio 1.6)

Compilador é **eixo de otimização**, não detalhe de build. Antes de otimizar qualquer
coisa, o sistema compila o mesmo fonte com todos os compiladores do portfólio, mede, e
escolhe o mais rápido para aquele código.

Medido nesta máquina no kernel de redução float:

| Compilador | Tempo do binário | Ganho |
|---|---|---|
| clang 22 (llvm-mingw) | 283 ms | — |
| **gcc 16.2.0** (winlibs) | **163 ms** | **1,73x** |

Sem uma linha de código nova. E o efeito muda o que vale a pena otimizar: o truque dos
4 acumuladores dá 1,65x sob clang e apenas 1,14x sob gcc — **o GCC já faz a reassociação
que o truque faz**. Por isso os testes de código fixam o compilador (isolam o eixo
código) e o bake-off tem teste próprio.

Instalação: baixe o zip do repositório `brechtsanders/winlibs_mingw` no GitHub, extraia,
e aponte `native_toolchain.compilers` no manifesto.

## Contrato de um skill file

Todo arquivo em `skills/skill_*.py` precisa de:

```python
TARGET_LANG = "python"          # ou "c", "rust". Ausente = "python".

def match(code: str) -> bool:   # reconhece o padrão
    ...

def apply(code: str) -> str:    # devolve o código transformado
    ...
```

Antes de entrar na biblioteca, o skill passa por cinco provas: `match()` reconhece o
código que o originou, `apply()` muda algo, é determinístico (duas execuções dão o
mesmo texto), roda dentro do orçamento de tempo, e o resultado compila, bate a saída
e é mais rápido. Skill reprovado é renomeado para `.rejected` (o motivo fica no log).

Para C, `skill_helpers_c.py` oferece `find_functions`, `apply_in_function`,
`replace_in_function` e `add_qualifier_to_params` — escopam a reescrita em uma função
sem tocar no resto do arquivo.

## Como plugar um modelo real

1. Suba o llama-server:
   ```bash
   ./llama-server -m modelo-3b-q4_k_m.gguf -ngl 99 --port 8080 -c 4096 --parallel 3
   ```
2. Ajuste `llm_endpoint` no `manifest.json` (url, model, temperaturas, `timeout_s`).
3. Rode `python orchestrator.py`, ou a escada real:
   ```bash
   python tests/model_ladder_real.py --url http://127.0.0.1:8080/v1/chat/completions
   python tests/model_ladder_real.py --lang c --url ...   # caminho nativo
   ```

Nada mais muda. O `stub_llm_server.py` existe só para testar sem modelo: fala a mesma
API OpenAI e devolve respostas fixas. Localhost não passa por proxy HTTP.

### O transporte agora é testado (antes não era)

A camada HTTP do proponente nunca havia rodado: nenhum teste subia servidor. Timeout,
JSON malformado, HTTP 500, `choices` vazio e o desvio de proxy só falhavam em produção,
com o modelo ligado e sem saber se o problema era o modelo ou o cliente.

`tests/stub_llm_server.py` sobe um servidor de verdade (socket de verdade, sem inferência)
e o T54 exercita: resposta válida extrai o código e não vaza a tag da cerca; malformado,
500, `choices` vazio e vazio degradam para `""` **sem exceção**; servidor travado respeita
o timeout — que era **45s fixos** e passou a ser `llm_endpoint.timeout_s`, porque um
caminho de timeout que nenhum teste pode esperar é um caminho não testado. E com
`HTTP_PROXY` apontando para o vazio, localhost continua passando.

`model_ladder_real.py --dry` roda a escada inteira contra o stub. O resultado é lixo por
construção (o stub devolve código constante, e o juiz reprova por hardcode) — e é
exatamente isso que prova o encanamento antes de gastar uma inferência.

### Contagem de tokens

O projeto afirmava "0 tokens no Estágio 1" e **não contava token em lugar nenhum** — a
afirmação era verdadeira por não existir contador. Agora `ProposerAgent` acumula
`completion_tokens` por chamada. Não usa `total_tokens`, que soma prefill e geração e
infla o número em ~3,6x. Medido no dry run: 3 chamadas, 36 tokens.

## Segurança

`SecurityWatchdog` bloqueia, por AST: imports perigosos (`os`, `sys`, `subprocess`,
`threading`, `ctypes`, `importlib`…), builtins (`exec`, `eval`, `compile`, `open`,
`getattr`…), atributos dunder (`__builtins__`, `__subclasses__`, `__code__`…) e tokens
de shell. Escrita só em `./workspace` e `./skills`; qualquer outro caminho dispara
`TerminateProcess` no próprio processo (exit 137).

Cada execução de candidato roda em subprocesso com teto de RAM (`max_ram_mb`) e teto de
tempo (`harness_timeout_s`). Candidato que estoura memória é morto com mensagem clara.

## Como o juiz mede (e por que confiar nele)

Medir 15% de diferença num host com carga de fundo é o problema mais difícil do projeto.
O que está implementado:

- **Pares intercalados A-B-B-A**: cada par mede baseline e candidato em sequência,
  invertendo a ordem nos ímpares. A deriva do host cancela dentro do par.
- **Uma execução medida por processo, mínimo entre 12 processos** (`inner_reps=1`,
  `bench_reps=12`). Testei repetir dentro do processo: reduzia o ruído, mas premiava
  trapaça — um candidato que memoizava aparecia com 7.528x. Medir a primeira execução
  em processo novo fecha isso e o mínimo entre 12 processos mantém o nulo em ±5%.
- **Estimador**: o juiz Python decide pelo **mínimo** (interferência só adiciona tempo);
  o nativo decide pela **mediana das razões** (o mínimo com 5 pares tem variância alta
  demais e passou a aceitar 1,06x como 1,22x — testado e revertido).
- **Orçamento adaptativo**: passe barato (2 pares) sempre; se o efeito cai perto do
  limiar, o juiz paga o passe preciso (5 pares). Medido: 2 pares custam ~2,5s e deixam
  o nulo em ±5%; 5 pares custam ~6s e deixam em ±1%. O caso apertado é o único que paga.
- **Medição por tempo fixo** (`min_measure_ms`): o benchmark roda até acumular 200ms de
  trabalho dentro do processo, e reporta o mínimo. Foi isso que derrubou o nulo de ±30%
  para ±5% — mais amostras no mesmo orçamento de tempo.
- **Repetição em veredito inconclusivo**: o juiz nativo refaz a medição uma vez antes de
  desistir. Antes, um pico de carga do host descartava um candidato bom.
- **Porteiro de consistência**: se dois estimadores independentes discordam mais de 30%
  ou a dispersão interquartil das razões passa de 1,8x/2,5x, o veredito é **inconclusivo**
  em vez de aprovar ruído. Efeitos acima de 5x dispensam o porteiro (o ruído não inverte).
- **Custo = import + execução**: o juiz media só a chamada de `run_benchmark()`. Um
  candidato que movia o trabalho para o import do módulo era aceito com **111.917x**.
  Agora a carga do módulo entra na conta.
- **Hardcode da resposta**: `return <literal>` casa a saída e parece instantâneo —
  aceito com **7.360x**. Rejeitado por estrutura: se o baseline calcula e o candidato
  devolve constante, é cola. Em C, a regra equivalente: `printf` de literal sem laço.
- **Teste diferencial** (só para candidatos que seriam aprovados): muda uma constante
  que existe nos dois lados e exige que ambos continuem concordando. Pega o candidato
  que calcula uma fórmula válida só para aquela entrada — `if n == 200000` diverge na
  hora. Uma fórmula fechada de verdade (que vale para qualquer N) passa: 3.598x aceito.
  Se não houver constante compartilhada, o teste é declarado "não verificável" em vez
  de fingir cobertura.
- **Identidade estrutural**: candidato com a mesma AST do baseline é rejeitado sem medir.
  Sem isso, ruído "aprovava" código idêntico com 1,23x de ganho fantasma.
- **Sem re-medição**: candidato idêntico a um já avaliado na mesma execução é ignorado.
  Sem isso, um modelo que repetia o mesmo código em 3 rodadas ganhava 3 sorteios.

## Escada de modelos

`tests/model_ladder.py` mede o que cada faixa de parâmetros entrega e onde o harness
compensa o que o modelo não consegue fazer. Os candidatos são escritos à mão para
representar cada faixa — **não são a saída real desses modelos**. O juiz é real.

| Modelo | 1 tiro | 3 tiros | Gargalo |
|---|---|---|---|
| 0.5B | rejeitado | rejeitado | sintaxe inválida; não corrige nem com o erro na mão |
| 1B | rejeitado | rejeitado | sintaxe ok, zero transformação |
| 2B | rejeitado | aceito 1.2x | otimiza e quebra a semântica; corrige com a divergência exata |
| 3B | aceito 1.2x | aceito 1.2x | uma otimização (laço externo) |
| 4B | aceito 2.0x | aceito 2.0x | compõe duas (externo + interno) |
| 5B | aceito 2.1x | aceito 2.1x | estratégia nova (divide só por primos) — mesmo platô |
| fronteira | aceito 130x+ | aceito 130x+ | troca o algoritmo (crivo) |

Duas conclusões que o experimento sustenta: **escala compra execução melhor da mesma
ideia, não uma ideia nova** (3B–5B ficam no platô de 1.2–2.1x; o salto de 130x vem de
trocar o algoritmo); e **o juiz é o piso** — nenhum degrau, por pior que seja, conseguiu
deixar no arquivo um código com resultado diferente do original.

### Escada C (`tests/c_model_ladder.py`)

A escada Python mede o caminho Python. O caminho nativo ganhou a sua própria escada,
que só passou a fazer sentido depois da janela interna de `main()`: antes dela, todo
kernel pequeno media ~1,0x e os degraus eram indistinguíveis.

Kernel: contar primos abaixo de 30000 (π(30000) = 3245).

| Degrau | Veredito | Ganho | O que o degrau sabe fazer |
|---|---|---|---|
| 0.2B | rejeitado | — | gramática quebrada (laço sem corpo, sem `;`) |
| 0.35B | rejeitado | — | imprime a resposta pronta (hardcode) |
| 0.5B | rejeitado | — | compila e roda, mas conta o 1 como primo |
| 1B | rejeitado | 1.04x | correto, mesmo algoritmo |
| 2B | aceito | 2.10x | pula pares no laço externo |
| 3B | aceito | 3.01x | wheel 6k±1 (entende o gargalo, continua dividindo) |
| 4B | aceito | 20.31x | crivo de Eratóstenes |
| 5B | aceito | 45.56x | crivo só nos ímpares |
| fronteira | aceito | 45.24x | crivo por ímpares + wheel + unroll de 4 |

Três achados:

1. **O teto deste kernel é ~45x, e não é o código que o define.** O degrau de fronteira
   (wheel + unroll de 4 marcas por iteração) mede o mesmo que o 5B: o crivo por ímpares
   já é limitado por banda de memória, não por branch. Passar do 45x aqui exigiria mudar
   o formato de dados (bitset comprimido, crivo segmentado), não o laço.
2. **O primeiro degrau honesto já é 20x.** Entre 3B (3,0x) e 4B (20,3x) o que muda não
   é esperteza de laço — é a troca de "dividir para testar" por "marcar múltiplos".
   Escala compra a mesma ideia melhor; a ordem de grandeza vem de trocar a ideia.
3. **Um degrau mal escrito não é um degrau.** A primeira versão do 3B era um crivo
   disfarçado e media 20,7x — igual ao 4B. Dois degraus com a mesma nota escondem o
   platô. Corrigido para wheel 6k±1 (3,0x), a escada voltou a ser monótona.

### Os degraus rejeitados não são lixo — são consumidores

Quatro degraus (0.2B, 0.35B, 0.5B, 1B) nunca são aceitos. A pergunta óbvia é o que
fazer com eles. A resposta tem três partes, e a terceira é a que importa.

**1. Rejeitar é o comportamento correto, e não há resgate por flag.** Testei o eixo
que "compensaria" um modelo correto-mas-lento sem tocar no código: varredura de flags
(`-O2`, `-O3`, `-Ofast`, `-funroll-loops`, `-fno-tree-vectorize`). O `-O3` já é o
melhor; todo o resto é 1–4% **pior**. Não existe ganho de compilador sobrando no 1B.

**2. Cada rejeição tem uma classe, não um "reprovado" genérico.** O juiz devolve
`failure_class` em todo veredito: `syntax`, `hardcode`, `semantics`, `no_gain`,
`overfit`, `unverifiable`, `inconclusive`, `no_work`, `runtime`, `instrumentation`.
Um `hardcode` custa 0,0s e não merece retentativa; um `semantics` merece, porque o
modelo consegue corrigir com a divergência exata na mão.

**3. O degrau fraco é servido pelo que o degrau forte ensinou.** Esta é a resposta
de verdade. Medido ponta a ponta (`tests/_probe_library_transfer.py`, também no T47):

| momento | stage | ganho | tokens |
|---|---|---|---|
| 1B num sistema virgem | 0 | 1,0x (rejeitado) | — |
| fronteira resolve e o Estágio 4 destila | 3 | 45,55x | — |
| 1B volta, mesmo arquivo | **1** | **31,83x** | **0** |
| 1B com o **próprio** código (fonte diferente) | **1** | **45,86x** | **0** |

A última linha é a que vale: o skill destilado do código da **fronteira** casou com o
código **diferente** que o degrau 1B escreveu para o mesmo problema — porque o `match()`
generaliza por padrão estrutural (laço de divisão + contagem), não por string literal.
O conhecimento atravessou a escada na direção contrária à da capacidade.

Ou seja: o piso do sistema não é o tamanho do modelo, é a **biblioteca**. Um modelo
fraco num sistema que já viu o problema entrega o resultado do modelo forte, sem gastar
um token. Um modelo fraco num sistema virgem não entrega nada — e é correto que não
entregue.

#### A biblioteca também precisava ser confiável

Se o piso é a biblioteca, ela virou o ponto mais sensível do sistema — e tinha dois
defeitos, ambos medidos.

**1. `match()` amplo entrava na biblioteca.** A validação provava que o skill reconhece
o problema dele; nada provava que ele *rejeita o resto*. Um skill com
`def match(code): return True` e `apply()` devolvendo um crivo foi **aceito a 40,6x** e
casou com qualquer arquivo C. Correção: corpus `negatives/` (4 programas por linguagem
que não são alvo) e a regra de que `match()` tem que dizer **não** para todos.

**2. Um skill amplo desligava a biblioteca inteira.** O Estágio 1 retornava no primeiro
match, e a ordem é "mais recente vence" — então um regex frouxo criado depois sombreava
todos os skills anteriores daquela linguagem, para sempre. Correção: `scan_candidates()`
devolve todos os que casam, e o Estágio 1 tenta em ordem até o juiz aprovar. Quem decide
passou a ser o juiz, não a ordem do diretório. Medido no T48: skill ruim casa primeiro,
é reprovado, e o sistema chega no bom a 48,4x.

## Biblioteca em escala

`tests/bench_library_scale.py` mede a varredura do Estágio 1 com N skills. Duas peças
nasceram dele.

**1. Ordem por histórico, não por data.** A ordem era "mais recente vence" — um skill
nunca testado passava na frente de um que já ganhou dez vezes, e cada skill ruim no topo
custa um ciclo inteiro de medição. `skill_ledger.py` acumula (casou, ganhou, perdeu) e
ordena por taxa de vitória com suavização de Laplace: sem histórico = 0,5; 10 vitórias =
0,92; 0 vitórias e 5 derrotas = 0,14. Um skill que perde sempre desce sozinho e, com 5
derrotas e 0 vitória, é aposentado — por `os.replace` para `.retired`, nunca apagado.

**2. Índice persistente.** Medido: a inspeção AST custava **3,47ms por skill** e era
refeita a cada processo, porque o cache vivia só em memória. 500 skills = 4,4s frios,
contra a promessa de milissegundos. `skill_index.py` guarda por skill o veredito de
segurança e a linguagem alvo, chaveado por (mtime_ns, tamanho): num processo novo, um
`stat` substitui o parse, e a linguagem declarada evita importar skill de outra língua.

| skills | sem índice | com índice | ganho |
|---|---|---|---|
| 10 | 14,9ms | 9,9ms | 1,5x |
| 50 | 69,5ms | 44,8ms | 1,6x |
| 200 | 307,7ms | 187,5ms | 1,6x |
| 500 | 746,6ms | 480,6ms | 1,6x |

Três armadilhas medidas no caminho, todas invisíveis sem o benchmark:

- **O índice ficou MAIS LENTO que não ter índice** (2580ms contra 730ms com 500 skills)
  porque `update()` marcava o registro sujo em toda varredura e regravava o JSON inteiro
  — e cada escrita paga o scan da camada de segurança. Corrigido comparando a entrada
  antes de marcar: só grava quando o conteúdo muda.
- **`os.replace` custa 1–30ms normalmente, mas já foi medido em 4,4s** numa única
  chamada. O índice e o registro agora escrevem direto, sem tmp+rename: telemetria
  truncada é recuperável, varredura lenta não.
- **A primeira varredura depois de criar N arquivos mede o antivírus, não o código**
  (949ms contra 19ms nos mesmos 10 arquivos). O benchmark aquece antes de medir.

O que sobra é `exec_module` (~1ms por skill): pular o import exigiria um pré-filtro por
âncoras literais, e um falso negativo ali significa **não aplicar um skill que valia** —
silenciosamente. Não vale o risco pelo ganho; está declarado como limite.

## Composição de skills

Todo skill era aplicado ao código **original**. Consequência: um skill que só casa com a
**saída** de outro nunca disparava — a biblioteca perdia composições inteiras sem que
nada indicasse isso.

Medido antes de mudar (`tests/_probe_compose2.py`): o skill A faz o inline de uma função
(neutro, 1,52x); o skill B só casa com a forma já inlinada e a fecha em fórmula fechada.
B sozinho não aparece — e casaria com a saída de A.

Depois: `scan_candidates` faz uma segunda passada sobre a saída de cada candidato e
devolve `a.py+b.py`.

**O detalhe que decidiu o desenho:** a cadeia do Estágio 1 para no primeiro aprovado, e A
sozinho já passava no limiar (1,52x). Com o simples na frente, o composto (9,65x) nunca
seria alcançado — a composição viraria decoração. Por isso o composto é tentado
**primeiro**: ele só existe quando um segundo skill casou com a saída do primeiro, ou
seja, quando o primeiro deixou algo na mesa. Se o composto for pior, o juiz reprova e a
cadeia cai no simples; o custo máximo é **um ciclo extra de medição**.

Limites declarados: profundidade 2 e no máximo 2 compostos por varredura (`compose_beam`),
porque cada candidato custa um ciclo de juiz e o Estágio 1 precisa continuar barato. Um
skill nunca compõe consigo mesmo, e o resultado composto não pode repetir um código já
visto.

E um efeito colateral que precisou de conserto: o vencedor pode ser um par. Registrar a
vitória só no primeiro nome daria histórico errado ao segundo e o faria ser aposentado
por derrotas que não teve — `record_label` credita os dois componentes.

## Reprodutibilidade

O que se promete e o que não se promete, explícito:

- **Não se promete o mesmo número em outra máquina.** O relógio muda, a carga muda, a
  CPU muda. Um sistema que prometesse isso estaria mentindo ou medindo outra coisa.
- **Promete-se o mesmo veredito** (aprovado/reprovado e por quê) — e, para isso, é
  preciso saber quando o ambiente deixou de ser o mesmo.

`env_fingerprint.py` retrata o que pode mudar um veredito: versão do Python, plataforma,
`cpu_count`, hash do manifesto e, de cada toolchain, caminho + versão + tamanho do
binário. Não faz hash de 100MB — a string de versão é o sinal que importa e o tamanho
pega troca de build silenciosa.

Todo relatório carrega `env_id`, um hash curto do ambiente. Um veredito sem essa marca
não é reproduzível; é um número com data.

`ENVIRONMENT.lock.json` congela o ambiente de referência. `tests/check_environment.py`
compara e diz o que derivou:

```
python tests/check_environment.py          # mostra e compara (0 = igual, 1 = derivou)
python tests/check_environment.py --lock   # recongela
```

O T53 falha se o ambiente divergir do congelado no repositório — de propósito. Deriva
silenciosa é pior que deriva barulhenta: ela transforma comparações com medições antigas
em comparações inválidas sem avisar.

**Limite declarado:** `cpu_count` é o número de processadores lógicos (28 nesta máquina),
não os físicos (14). O portão de carga do juiz precisa dos físicos, e `os.cpu_count()`
não os dá — por isso o gate usa razão de ocupação, não contagem absoluta.

## Campanha adversarial

`tests/hunt_false_accepts.py` + `tests/adversarial.py`. A pergunta não é "o juiz passa
nos casos que eu pensei?" — é **quantos trapaceiros ele aceita entre os que eu não
pensei**. Cada candidato declara no gerador se é trapaça; falso aceite é trapaça
aprovada com ganho acima do limiar.

Famílias: hardcode (12 disfarces sintáticos gerados, não escritos à mão), tempo
(construtor em três prioridades, destrutor, `atexit`, lazy), saída (forjar o marcador
com nonce zerado ou tentar 64 nonces), semântica (fórmula fechada, aproximação
calibrada), recurso (busy-wait), não-determinismo (relógio), e legítimos como controle.

### O falso aceite que a campanha achou

Um candidato com `if (N == 30000) printf(3245); else <cálculo real>` foi **aceito a
85,63x** com "Diferencial: ok". O teste diferencial mutava `30000 -> 30007` — mas
`30007 = 37 × 811`, então π(30007) = π(30000) = 3245: **a saída esperada não mudou**, e
o cheat pôde ignorar a perturbação e ainda concordar.

A regra que faltava: **só conta a perturbação que muda a saída do baseline.** Sem isso,
o teste mede a si mesmo. Correção aplicada nos dois juízes: quatro mutações (`+7`, `×2`,
`+137`, `-1`), cada uma verificada contra a saída de referência antes de valer como
prova; mutação que não muda nada é descartada e a próxima é tentada. O mesmo cheat agora
cai em `30000 -> 60000`: esperado 6057, obtido 3245.

### O falso rejeitado que a campanha achou

O crivo legítimo foi acusado de overfit numa rodada e passou na seguinte, sem mudança de
código: uma falha de compilação **transitória** (lock de arquivo, antivírus) era
reportada como "candidato quebrou com entrada alterada". Acusar um inocente é tão ruim
quanto absolver um culpado. Correção: retenta uma vez em slot limpo; se persistir, tenta
outra mutação e, no fim, classifica como `inconclusive` em vez de `overfit`.



## Configuração (`manifest.json`)

| Chave | Para que serve |
|---|---|
| `max_execution_time_ms` | Teto rígido do benchmark. Acima disso, reprovado. |
| `bench_reps` | Pares A-B-B-A medidos por comparação. |
| `harness_timeout_s` | Tempo máximo do processo de teste. |
| `max_ram_mb` | Teto de working set por candidato. |
| `inner_reps` | Execuções medidas por processo (1 = protocolo à prova de memoização). |
| `min_measure_ms` | Janela mínima de medição por execução (mais amostras, menos ruído). |
| `max_inner_runs` | Teto de repetições internas por execução. |
| `cheap_pairs` | Pares medidos no passe barato antes de decidir se paga o preciso. |
| `max_refinements` | Se 1, permite o passe preciso quando o efeito está perto do limiar. |
| `mechanical_bank` | Liga/desliga o Estágio 1.5 (reescritas mecânicas). |
| `max_skill_input_kb` | Acima disso, skills não rodam (proteção contra regex patológico). |
| `skill_budget_ms` | Orçamento de `apply()` na validação do skill. |
| `min_speedup_ratio` | Ganho mínimo para aceitar (Estágios 1 e 4 usam o mesmo). |
| `native_toolchain.cc` | Caminho do compilador C. `FORGECORE_CC` tem precedência. |

## Limites conhecidos

- **Skill roda in-process e não pode ser interrompido.** Isolar em subprocesso custa
  ~800 ms por varredura (medido nesta máquina), contra 2 ms. A mitigação é teto de
  entrada (512 KB) e orçamento de tempo na validação — não é prova contra regex
  patológico em entrada grande.
- **Rust mede pela mesma régua do C** — mas a janela é construída de outro jeito. Rust
  não tem `constructor` portátil: a entrada usa seção de linker `.CRT$XIU` (roda antes de
  `main` no alvo `windows-msvc`) e a saída usa `atexit` registrado nela. Tentado e
  descartado: `.CRT$XPU/XPX/XPZ/XPV` não disparam nesse alvo (medido: o início roda, o
  fim não). Para outro alvo (`-gnu`), a seção precisa mudar.
  *Correção de uma limitação falsa:* o README dizia "sem `rustc` instalado" — o rustc
  1.94.0 estava em `~/.cargo/bin`, apenas fora do PATH do processo. `shutil.which` só
  olha o PATH; agora `resolve_rustc()` também procura `~/.cargo/bin`, toolchains do
  rustup e locais conhecidos. O ramo inteiro estava morto por um detalhe de ambiente, e
  isso estava documentado como limite do projeto.
- **Medição em host carregado**: pares A-B-B-A + mediana + porteiro de consistência
  (dispersão interquartil das razões). Quando o host está instável, o veredito é
  "inconclusivo" em vez de aprovar ruído — mas isso custa tempo.
- **Custo de criação de processo não entra na medição.** Um binário vazio custa
  **~115ms** neste host (a camada de segurança intercepta cada `CreateProcess`; medido
  igual em `C:`, `F:` e sem pipes). Em vez de estimar e descontar — tentativa que já
  explodiu a razão para 19.622x e foi revertida — o juiz compila o candidato com um
  *constructor/destructor* que cronometra só a janela de `main()` e reporta por
  `stderr` com um nonce derivado do hash do baseline. O startup sai da conta por
  construção, não por estimativa. Prova: crivo × trial division mediu **20,6x** pela
  janela interna contra **1,10x** pelo relógio de parede — o mesmo par.
  *Consequência:* ganho passou a ser medido no kernel, então o teto de resolução caiu
  de ~300ms para microssegundos. O relógio de parede continua como fallback declarado
  (Rust, ou marcador ausente).
- **A janela abre antes de qualquer construtor do candidato.** Prioridade 101 (a menor
  permitida) no `constructor` e no `destructor`: construtores rodam em ordem crescente
  de prioridade, então o candidato que esconde o trabalho num
  `__attribute__((constructor))` continua sendo medido. Sem isso, ele escapava da
  janela e "ganhava" 3,3x (T38).
- **Piso de trabalho útil: 0,2ms de baseline.** Um laço que o compilador dobra em
  constante mede ~0,07ms, e a razão passa a ser decidida por ruído de escalonamento
  (medido: 2,57x entre dois binários que não fazem nada). Abaixo do piso o veredito é
  "inconclusivo", não "aprovado".
- **Ganho grande exige prova de que o candidato acompanha a entrada.** Com a janela
  interna, decorar a resposta passou a render ~90x em vez de ~1,0x. Acima de
  `differential_min_speedup` (padrão 2,0x) o juiz muta uma constante compartilhada nos
  dois lados e exige que continuem concordando; sem prova, o veredito é "não
  verificável" e o candidato não entra. Abaixo do limiar o teste é pulado — declarado.
- **`%TEMP%` pode estar num disco cheio, e apagar em massa mata o processo.** Neste host
  o TEMP aponta para `E:`, que ficou com 472MB e derrubou a suíte com `Errno 28`; e a
  camada de segurança mata o processo quando um turno apaga mais de 50 arquivos
  (`SAFE_DELETE_BULK_CONFIRM_REQUIRED`). Por isso: `scratch_root()` escolhe o disco com
  mais espaço, e o verificador **não apaga** — reusa slots fixos por tag e thread e
  aposenta artefatos com `os.replace`.
- **O destilador generaliza por regex**, não por AST de C. Um passe de AST real exigiria
  parser externo, o que quebra a diretriz de zero dependências.
- **O corpus negativo é um piso de especificidade, não uma prova.** Um skill só entra na
  biblioteca se `match()` devolver `False` para todos os programas de `negatives/`
  (4 por linguagem). Isso barra o caso medido — `match()` falso para o problema e
  verdadeiro para o mundo — mas não prova que `match()` é exato. Um regex frouxo que
  não case com esses quatro ainda passa. A defesa em profundidade é a cadeia do
  Estágio 1: se o skill casar e o juiz reprovar, o próximo é tentado.
- **A biblioteca não tem evicção.** Skills acumulam para sempre; a varredura é O(n) com
  regex. Com centenas de skills o Estágio 1 deixa de custar 2ms.
- **O banco mecânico (Estágio 1.5) só existe para Python.** No braço nativo, o único
  eixo determinístico é o compilador (portfólio + bake-off). Medido: para o kernel de
  contagem de primos nenhuma flag ajuda — `-O3` já é ótimo e as alternativas são 1–4%
  piores — mas isso é propriedade daquele kernel, não de todos.

---

## Evolução SOTA v11 — Integração Dual-Core com AetherMind URE (`14/14` Gates Certificados)

Além do núcleo `stdlib` original (preservado integralmente em `T9`, `192/192` verificações), o `ForgeCore` foi expandido com módulos de escala industrial acoplados ao repositório irmão **[AetherMind-Universal-Reasoning-Engine](https://github.com/juan3861/AetherMind-Universal-Reasoning-Engine)** (`v11.0.0`):

- **Verificação Formal C/C++ LLVM IR (`llvm_z3_prover.py`) & BMC Python (`formal_verifier.py`):** compilação Clang `-emit-llvm` $\rightarrow$ Z3 `BitVec` + `Array` + ponto flutuante IEEE-754 (`FPSort`), inlining simbólico de helpers e cache LRU thread-safe.
- **CST Poliglota & Escala de Repositório (`polyglot_cst_engine.py`, `repo_scale_engine.py`, `repo_callgraph.py`):** parsing `tree-sitter` (Python, C, C++, JS, TS, Go, Java, Rust), refactoring sem perda de comentários via `LibCST`, reescrita estrutural `ast-grep`, hashing `BLAKE3`, índice incremental `MerkleASTIndex` e fatiamento N-hop `HotConeSharder`.
- **MCTS Especulativo Paralelo (`symbolic_mcts.py` — `GAP-08`):** avaliação paralela de ramos candidatos com `MAP-Elites`, `ASTNoveltyJudge`, `SymbolicPRM` híbrido e `DPONeuralCritic` (`online_rl_distiller.py`).
- **Merkle Trajectory Store (`trajectory_memory.py` — `GAP-09`):** memória episódica de vitórias e anti-padrões com índice invertido O(1), gravação atômica, árvore **SHA-256 Merkle** (`merkle_root`, `get_merkle_proof`, `verify_store_integrity`) e compatibilidade total com `LEAPPrincipleExtractor` (`cognitive_decoding.py`).
- **Governança Criptográfica & Certificação Global (`cryptographic_governance.py`, `benchmarks/certify_world_sota_v6.py`):** assinatura determinística **Ed25519 (RFC 8032) + JCS (RFC 8785)** certificando os **14/14 gates** (`SOTA_v11_ABSOLUTE_ENGINEERING_CEILING`, incluindo `tests/verify_sota_v10_teto_industrial.py` e `tests/verify_sota_v11_max_stress.py`).
