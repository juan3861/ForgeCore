# Estratégia competitiva: o que extrair de cada projeto

Análise feita em 04/11/2026 sobre OpenEvolve, ShinkaEvolve, Codeflash, STOKE/Souper/Minotaur
e EffiSkill. Para cada um: o mecanismo concreto que é superior, e onde plugaria no ForgeCore.

A pergunta que guia não é "o que eles têm" — é **"o que vale copiar, e o que custaria"**.

---

## 1. OpenEvolve — 7,6k★, v0.4.1, 80+ contribuidores

Implementação open-source do AlphaEvolve. O mais maduro do nicho evolutivo.

| mecanismo | o que é | valor para o ForgeCore |
|---|---|---|
| **MAP-Elites** | qualidade-diversidade: mantém uma população de programas distribuídos em dimensões de característica, não só o melhor | É o antídoto exato contra a gula do Estágio 1 (parar no primeiro aprovado). Com população, o "A dá 2x e A+B dá 20x" é resolvido naturalmente |
| **Ilhas + migração** | várias populações isoladas; as melhores migram periodicamente | evita convergência prematura; dá diversidade de abordagens |
| **Ensemble de LLMs** | combinação ponderada de modelos | direto: o manifesto já tem `llm_endpoint`; faltam múltiplos endpoints |
| **Feedback de artefato** | erro do avaliador vai integral para o próximo prompt | **já temos** — o `feedback_log` do Estágio 2 |
| **Multi-objetivo (Pareto)** | velocidade × legibilidade × memória automaticamente | o juiz hoje só mede tempo; Pareto seria o próximo eixo |
| **EVOLVE-BLOCK** | marca o trecho mutável; o resto é fixo | evita o modelo reescrever o que não deve; **barato e valioso** |

**Adotar primeiro:** `EVOLVE-BLOCK` (custo mínimo, ganho imediato de foco).
**Adotar depois:** MAP-Elites — mas exige a métrica comparável da fase 1 abaixo.

---

## 2. ShinkaEvolve — Sakana AI, 1,5k★, ICLR 2026

O mais sofisticado em **economia de orçamento**.

| mecanismo | o que é | valor |
|---|---|---|
| **Banda UCB para ensemble** | modelos baratos ganham mais tentativas; os caros só quando provam melhor | resolve "quanto gastar por tentativa" sem chute. Directo no `ProposerAgent` |
| **Teto de custo em USD** | `max_api_costs` interrompe o loop | o ForgeCore não sabe quanto gastou — hoje conta tokens mas não tem teto |
| **Meta-evolução do prompt** | o system prompt evolui; arquivo de 10 prompts, amostrados por UCB | o prompt é o "código" que ninguém otimiza. Aqui ele evolui também |
| **Novelty search por embedding** | impede a população de colapsar numa solução só | exige embeddings = dependência externa. Conflito com zero-dependências |
| **Async 5-10x** | propostas e avaliações concorrentes com suavização EWMA | o ForgeCore já tem `ThreadPoolExecutor`; falta aplicar no laço evolutivo |
| **Tipos de patch** | diff (60%), reescrita (30%), crossover (10%) | dá diversidade de *forma*, não só de conteúdo |

**Adotar primeiro:** teto de custo + banda UCB. São ~100 linhas e transformam o Estágio 2
de "custa o que custar" em "custa no máximo X".

**Não adotar (por enquanto):** novelty search por embedding. Quebra a diretriz de zero
dependências por um ganho que o ledger já dá de graça (histórico de vitórias).

---

## 3. Codeflash — 248★ mas 8.045 commits, usado por Pydantic e Roboflow

O mais maduro como **produto**. Menos estrelas que os evolutivos, mais chão real.

| mecanismo | o que é | valor |
|---|---|---|
| **Testes de regressão gerados** | gera testes novos + roda os existentes | o ForgeCore compara saída em UMA entrada. Codeflash prova comportamento com uma suíte |
| **Suíte de testes como contrato** | sem testes, não otimiza | **o ForgeCore é mais frágil aqui**: uma entrada + differential não é uma suíte |
| **PR com explicação** | ganho %, prova de corretude, explicação | o ForgeCore grava o arquivo e cala. Comunicação é parte do produto |
| **Ação de GitHub** | otimiza todo PR novo | o ForgeCore não tem lifecycle, só execução pontual |
| **4 linguagens** | Python, JS/TS, Java | o ForgeCore tem C/Rust/Python com Rust meio morto |

**Adotar primeiro:** geração de testes de regressão. É a maior fragilidade real do juiz:
differential muta UMA constante; uma suíte de N entradas pega overfit que o differential
não pega. E é compatível com a filosofia determinística — testes são execução também.

---

## 4. STOKE / Souper / Minotaur — superotimizadores formais

Décadas de pesquisa. Nada de LLM.

| mecanismo | o que é | valor |
|---|---|---|
| **Prova de equivalência por SMT** | Z3 prova que a reescrita é semanticamente igual | o ouro absoluto: não é "passou nos testes", é **prova**. Só funciona em escopo pequeno (instruções, funções curtas) |
| **Síntese dirigida** | busca no espaço de instruções guiada por custo | STOKE usa MCMC; Souper usa síntese supergravada |
| **Minotaur (SIMD)** | síntese focada em código SIMD; +7,3% médio no GMP | o ForgeCore mede SIMD mas não o *sintetiza* |

**Adotar:** não é agora. Prova formal é um universo próprio (solver, encoding de
semântica). Mas é o horizonte: "o juiz que PROVA" é o fim da linha da confiança.
Registrar como direção, não como tarefa.

---

## 5. EffiSkill — arXiv 2603.27850, mar/2026

**O mais próximo do ForgeCore.** E o mais instrutivo, porque escolheu o oposto.

| mecanismo | o que é | valor |
|---|---|---|
| **Skill cards estruturados** | cada skill é um cartão com: gatilhos, passos, efeito esperado, armadilhas, **quando NÃO usar**, exemplo mínimo | o skill do ForgeCore é só `match/apply`. Sem "quando não usar", um skill amplo é uma bomba (e foi: a biblioteca envenenável) |
| **Dois níveis** | **Operator Skills** (transformação concreta) + **Meta Skills** (como escolher e compor) | o ForgeCore não distingue. A separação é o que permite compor sem mágica |
| **Mineração offline** | traço → assinatura → cluster (TF-IDF + embedding, k por silhueta) → cartão | o ForgeCore destila de UM caso. Eles de 900 pares, com cluster e merge |
| **Diagnóstico → recuperação → planos → candidatos** | pipeline estruturado, 2-3 planos por recuperação | substitui "primeiro aprovado" por "explorar rotas" |
| **Protocolo OPT@k** | k=8 candidatos, ranking por testes públicos (20%), avaliação final nos privados (80%) | **a peça mais valiosa de todas** — é o que torna o resultado comparável com a literatura |
| **Abate (ablation)** | sem recuperação: OPT@8 cai de 37% para 27%; com skills aleatórias: cai para 27% | prova que não é a biblioteca que ajuda, é a biblioteca CERTA. O ledger do ForgeCore é a mesma intuição |

**O que NÃO copiar:** *execution-free*. É a escolha deles por necessidade de deployment —
e é exatamente o que o ForgeCore recusa. O argumento deles ("muitos ambientes não têm
sandbox") é real, mas é o argumento de quem não pode medir. O ForgeCore pode.

**Adotar primeiro:** o formato de cartão + o protocolo OPT@k. Os dois se encaixam: o
cartão diz quando aplicar, o protocolo diz se valeu.

---

## 6. O que o ForgeCore tem que NINGUÉM tem

Registro honesto, para não virar autocomplacência:

1. **O juiz.** Janela instrumentada de `main()` com nonce derivado do hash do baseline,
   teste diferencial que só aceita perturbação *observável* (a mutação que não muda a
   saída esperada não prova nada — achado medido: cheat de 85x), porteiro de ruído
   independente da magnitude, taxonomia de falha em 11 classes.
2. **Campanha adversarial com taxa de falso aceite publicada.** 34 classes de trapaça,
   0 aceites. Não achei nenhum projeto que publique esse número.
3. **Biblioteca com composição verificada + cadeia de fallback.** Um skill amplo é
   barrado por corpus negativo e não sombreia os outros.
4. **Dependência zero.** Stdlib do Python.

Isso é rigor de laboratório. Não é produto — e não é pesquisa publicada.

---

## 7. Plano de implementação

Ordenado por **o que destrava o resto**, não por facilidade.

### Fase A — Protocolo OPT@k e benchmark público (EffiSkill) · **prioridade 1**

- Rodar no **EffiBench-X** (623 tarefas, C++ e Python) com o protocolo oficial:
  k=8 candidatos, ranking por 20% de testes públicos, avaliação nos 80% privados.
- O ForgeCore ganha a função `rank_by_public_tests()`.
- **Critério de saída:** um número OPT@k comparável com os publicados do EffiSkill
  (GPT-5-mini: Python 26,5/37,4; C++ 44,6/66,8). Se o ForgeCore perder, sabe-se onde.
- **Por que primeiro:** sem isso, todo o resto é opinião sobre um kernel de brinquedo.

### Fase B — Geração de testes de regressão (Codeflash) · **prioridade 2**

- ProposerAgent gera N casos de entrada a partir do código; o juiz roda baseline e
  candidato em TODOS eles. Overfit em uma entrada morre aqui.
- Entra no `differential_check` como segunda camada (differential continua — ele pega
  o que os testes gerados podem não pegar).
- **Critério de saída:** os cheats `hc_desvio_entrada`, `hc_tabela` e `hc_switch` da
  campanha adversarial continuam rejeitados **mesmo com a entrada original removida
  da comparação**.

### Fase C — Cartões de skill (EffiSkill) · **prioridade 3**

- Estender o formato: além de `match/apply`, campos `triggers`, `expected_effect`,
  `pitfalls`, `when_not_to_use`.
- O gate de especificidade já existente passa a consumir `when_not_to_use`.
- **Critério de saída:** um skill que casa com `negatives/` é barrado pelo cartão antes
  mesmo do teste.

### Fase D — Mineração offline (EffiSkill) · **prioridade 4**

- Corpus: pares lento/rápido do **PIE** (público, com medição gem5) — 900 pares Python.
- Pipeline: traço → assinatura → cluster → cartão. Clustering sem embedding externo
  (TF-IDF da stdlib + k por silhueta) para manter zero dependências.
- **A diferença proposital:** cada skill minerado entra na biblioteca **só depois de
  passar pelo juiz em execução**. É o que EffiSkill não faz.
- **Critério de saída:** biblioteca com ≥20 skills minerados, cada um com veredito
  registrado, e taxa de falso aceite medida sobre eles.

### Fase E — Teto de custo e banda UCB (ShinkaEvolve) · **prioridade 5**

- `max_cost_tokens` no manifesto; o laço para.
- Ensemble: múltiplos `llm_endpoint`, cada skill modelado por banda UCB no histórico
  do ledger (o ledger já tem vitórias/derrotas — é o mesmo dado).
- **Critério de saída:** o Estágio 2 nunca passa do teto, e o modelo caro é chamado
  menos que o barato quando o barato ganha.

### Fase F — EVOLVE-BLOCK e população (OpenEvolve) · **prioridade 6**

- Marcadores no código delimitando o mutável.
- MAP-Elites sobre os k=8 candidatos da fase A: em vez de "o melhor", manter os
  distintos que passam (por assinatura estrutural).
- **Critério de saída:** o caso "A dá 2x e A+B dá 20x" resolvido sem compor manualmente.

### Não-planejado (com razão registrada)

- **Prova formal por SMT** (STOKE): universo próprio, solver, encoding. Direção de
  longo prazo, não tarefa.
- **Novelty search por embedding** (ShinkaEvolve): quebra zero-dependências; o ledger
  dá diversidade de graça.
- **JS/TS/Java** (Codeflash): largura sem altura. Melhor dominar C/Rust/Python.

---

## 8. A aposta

Tudo isso só tem sentido se a tese central for verdadeira: **modelos trapaceiam quando
ninguém mede, e medir em execução é o que separa otimização de alucinação.**

O EffiSkill aposta o contrário — e ganha sem medir. A Fase A existe para decidir isso
com número em vez de opinião: se o ForgeCore ganhar no benchmark deles *com* o juiz
ligado, a tese fica provada com evidência externa. Se perder, a pergunta passa a ser
se o custo da medição vale o que ela impede.
