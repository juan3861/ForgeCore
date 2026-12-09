# Corpus negativo

Programas que NÃO são nenhum dos alvos do projeto. Existem por um motivo só: um skill
destilado só entra na biblioteca se `match()` devolver **False** para todos eles.

Sem este corpus, `match()` pode ser `return True` e ainda assim passar na validação —
ele reconhece o código que o originou, reconhece a variante de formatação, e `apply()`
produz código válido e mais rápido. Medido: um skill assim foi aceito a 40,6x e casou
com QUALQUER arquivo C.

Isto é um piso de especificidade, não uma prova: cobre os casos conhecidos, não todos
os possíveis. Está declarado como limite no README principal.
