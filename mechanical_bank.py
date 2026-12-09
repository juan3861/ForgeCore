#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Banco de transformações mecânicas (Estágio 1.5).

Ideia: existe uma faixa de otimizações que não precisa de modelo nenhum — são
reescritas determinísticas, seguras por construção e validadas pelo mesmo juiz.
Se o banco resolve, o LLM não é acionado: zero token, zero latência.

Isso muda a economia do sistema: o modelo deixa de ser necessário para o que a
engenharia já sabe fazer, e passa a ser acionado só para o que sobra.

Toda transformação é candidata — nunca é aplicada direto. Quem decide é o juiz.
"""

import ast
import re


class _SumFold(ast.NodeTransformer):
    """`acc = 0` + `for x in it: acc += expr`  ->  `acc = sum(expr for x in it)`.

    Seguro por construção: exige que o corpo do laço seja UMA única atribuição
    aumentada (+=) ao mesmo nome, sem break/continue/return. A soma em Python
    começa em 0, igual ao inicializador — a ordem dos termos é preservada.
    """

    def __init__(self):
        self.applied = 0

    def visit_FunctionDef(self, node):
        new_body = []
        i = 0
        body = node.body
        while i < len(body):
            stmt = body[i]
            nxt = body[i + 1] if i + 1 < len(body) else None
            if (isinstance(stmt, ast.Assign) and nxt is not None
                    and isinstance(nxt, ast.For)):
                target = stmt.targets[0] if len(stmt.targets) == 1 else None
                zero = (isinstance(stmt.value, ast.Constant)
                        and stmt.value.value == 0)
                if (isinstance(target, ast.Name) and zero
                        and len(nxt.body) == 1
                        and isinstance(nxt.body[0], ast.AugAssign)
                        and isinstance(nxt.body[0].op, ast.Add)
                        and isinstance(nxt.body[0].target, ast.Name)
                        and nxt.body[0].target.id == target.id):
                    elem = nxt.body[0].value
                    # # MEDIDO: só compensa quando o elemento é o próprio alvo do laço
                    # (`acc += x`), que vira sum(iterável) rodando em C: 1.77x.
                    # A variante com expressão (`acc += i*3`) vira genexp e fica 0.94x —
                    # PESSIMIZAÇÃO. O banco não propõe o que a medição reprova.
                    if not (isinstance(elem, ast.Name) and elem.id == nxt.target.id):
                        new_body.append(stmt)
                        i += 1
                        continue
                    arg = nxt.iter
                    new_stmt = ast.Assign(
                        targets=[ast.Name(id=target.id, ctx=ast.Store())],
                        value=ast.Call(func=ast.Name(id="sum", ctx=ast.Load()),
                                       args=[arg], keywords=[]),
                    )
                    ast.copy_location(new_stmt, stmt)
                    ast.fix_missing_locations(new_stmt)
                    new_body.append(new_stmt)
                    self.applied += 1
                    i += 2
                    continue
            new_body.append(stmt)
            i += 1
        node.body = new_body
        self.generic_visit(node)
        return node


class _AppendToComprehension(ast.NodeTransformer):
    """`out = []` + `for x in it: out.append(expr)`  ->  `out = [expr for x in it]`.

    Seguro por construção: exige lista vazia literal, corpo de UMA única chamada
    `.append(...)`, sem break/continue/return, e o mesmo nome no alvo.
    """

    def __init__(self):
        self.applied = 0

    def visit_FunctionDef(self, node):
        body = node.body
        new_body = []
        i = 0
        while i < len(body):
            stmt = body[i]
            nxt = body[i + 1] if i + 1 < len(body) else None
            if (isinstance(stmt, ast.Assign) and nxt is not None
                    and isinstance(nxt, ast.For) and len(stmt.targets) == 1):
                target = stmt.targets[0]
                empty_list = (isinstance(stmt.value, ast.List)
                              and not stmt.value.elts)
                if (isinstance(target, ast.Name) and empty_list
                        and len(nxt.body) == 1
                        and isinstance(nxt.body[0], ast.Expr)
                        and isinstance(nxt.body[0].value, ast.Call)
                        and isinstance(nxt.body[0].value.func, ast.Attribute)
                        and nxt.body[0].value.func.attr == "append"
                        and isinstance(nxt.body[0].value.func.value, ast.Name)
                        and nxt.body[0].value.func.value.id == target.id
                        and len(nxt.body[0].value.args) == 1):
                    comp = ast.ListComp(
                        elt=nxt.body[0].value.args[0],
                        generators=[ast.comprehension(
                            target=nxt.target, iter=nxt.iter, ifs=[], is_async=0)],
                    )
                    new_stmt = ast.Assign(
                        targets=[ast.Name(id=target.id, ctx=ast.Store())], value=comp)
                    ast.copy_location(new_stmt, stmt)
                    ast.fix_missing_locations(new_stmt)
                    new_body.append(new_stmt)
                    self.applied += 1
                    i += 2
                    continue
            new_body.append(stmt)
            i += 1
        node.body = new_body
        self.generic_visit(node)
        return node


class _ArithmeticProgressionFold(ast.NodeTransformer):
    """`acc = 0` + `for x in range(...): acc += x` -> fórmula fechada O(1)."""

    def __init__(self):
        self.applied = 0

    def visit_FunctionDef(self, node):
        new_body = []
        i = 0
        body = node.body
        while i < len(body):
            stmt = body[i]
            nxt = body[i + 1] if i + 1 < len(body) else None
            if (isinstance(stmt, ast.Assign) and nxt is not None
                    and isinstance(nxt, ast.For) and len(stmt.targets) == 1):
                target = stmt.targets[0]
                zero = (isinstance(stmt.value, ast.Constant) and stmt.value.value == 0)
                if (isinstance(target, ast.Name) and zero
                        and len(nxt.body) == 1
                        and isinstance(nxt.body[0], ast.AugAssign)
                        and isinstance(nxt.body[0].op, ast.Add)
                        and isinstance(nxt.body[0].target, ast.Name)
                        and nxt.body[0].target.id == target.id
                        and isinstance(nxt.body[0].value, ast.Name)
                        and nxt.body[0].value.id == nxt.target.id
                        and isinstance(nxt.iter, ast.Call)
                        and isinstance(nxt.iter.func, ast.Name)
                        and nxt.iter.func.id == "range"):
                    args = nxt.iter.args
                    if len(args) == 1:
                        stop = args[0]
                        new_expr = ast.parse(
                            f"_n = {ast.unparse(stop)}; "
                            f"{target.id} = max(0, _n - 1) * max(0, _n) // 2 if _n > 0 else 0"
                        ).body
                    elif len(args) == 2:
                        start, stop = args[0], args[1]
                        new_expr = ast.parse(
                            f"_s, _e = {ast.unparse(start)}, {ast.unparse(stop)}; "
                            f"_k = max(0, _e - _s); "
                            f"{target.id} = _k * (_s + _e - 1) // 2 if _k > 0 else 0"
                        ).body
                    else:
                        new_body.append(stmt)
                        i += 1
                        continue
                    new_body.extend(new_expr)
                    self.applied += 1
                    i += 2
                    continue
            new_body.append(stmt)
            i += 1
        node.body = new_body
        self.generic_visit(node)
        return node


class _SumOfSquaresFold(ast.NodeTransformer):
    """`acc = 0` + `for x in range(1, N): acc += x * x` -> fórmula fechada O(1)."""

    def __init__(self):
        self.applied = 0

    def visit_FunctionDef(self, node):
        new_body = []
        i = 0
        body = node.body
        while i < len(body):
            stmt = body[i]
            nxt = body[i + 1] if i + 1 < len(body) else None
            if (isinstance(stmt, ast.Assign) and nxt is not None
                    and isinstance(nxt, ast.For) and len(stmt.targets) == 1):
                target = stmt.targets[0]
                zero = (isinstance(stmt.value, ast.Constant) and stmt.value.value == 0)
                if (isinstance(target, ast.Name) and zero
                        and len(nxt.body) == 1
                        and isinstance(nxt.body[0], ast.AugAssign)
                        and isinstance(nxt.body[0].op, ast.Add)
                        and isinstance(nxt.body[0].target, ast.Name)
                        and nxt.body[0].target.id == target.id
                        and isinstance(nxt.iter, ast.Call)
                        and isinstance(nxt.iter.func, ast.Name)
                        and nxt.iter.func.id == "range"):
                    elem = nxt.body[0].value
                    var_name = nxt.target.id if isinstance(nxt.target, ast.Name) else None
                    is_square = False
                    if isinstance(elem, ast.BinOp) and isinstance(elem.op, ast.Mult):
                        if (isinstance(elem.left, ast.Name) and elem.left.id == var_name
                                and isinstance(elem.right, ast.Name) and elem.right.id == var_name):
                            is_square = True
                    elif isinstance(elem, ast.BinOp) and isinstance(elem.op, ast.Pow):
                        if (isinstance(elem.left, ast.Name) and elem.left.id == var_name
                                and isinstance(elem.right, ast.Constant) and elem.right.value == 2):
                            is_square = True
                    if is_square and len(nxt.iter.args) == 2:
                        start, stop = nxt.iter.args[0], nxt.iter.args[1]
                        if isinstance(start, ast.Constant) and start.value == 1:
                            new_expr = ast.parse(
                                f"_n = {ast.unparse(stop)} - 1; "
                                f"{target.id} = (_n * (_n + 1) * (2 * _n + 1)) // 6 if _n > 0 else 0"
                            ).body
                            new_body.extend(new_expr)
                            self.applied += 1
                            i += 2
                            continue
            new_body.append(stmt)
            i += 1
        node.body = new_body
        self.generic_visit(node)
        return node


def _arithmetic_progression_fold(code: str):
    try:
        tree = ast.parse(code)
    except SyntaxError:
        return None
    tr = _ArithmeticProgressionFold()
    new_tree = tr.visit(tree)
    if not tr.applied:
        return None
    ast.fix_missing_locations(new_tree)
    try:
        return ast.unparse(new_tree)
    except Exception:
        return None


def _sum_of_squares_fold(code: str):
    try:
        tree = ast.parse(code)
    except SyntaxError:
        return None
    tr = _SumOfSquaresFold()
    new_tree = tr.visit(tree)
    if not tr.applied:
        return None
    ast.fix_missing_locations(new_tree)
    try:
        return ast.unparse(new_tree)
    except Exception:
        return None


def _sum_fold(code: str):
    try:
        tree = ast.parse(code)
    except SyntaxError:
        return None
    folder = _SumFold()
    new_tree = folder.visit(tree)
    if not folder.applied:
        return None
    ast.fix_missing_locations(new_tree)
    try:
        return ast.unparse(new_tree)
    except Exception:
        return None


_C_LOOP = re.compile(
    r"(?m)^(\s*)(\w+)\s*=\s*0\s*;\s*\n"
    r"(\s*)for\s*\(\s*int\s+(\w+)\s*=\s*0\s*;\s*\4\s*<\s*(\w+)\s*;\s*\4\+\+\s*\)"
    r"\s*\n?\s*\2\s*\+=\s*([^;]+);"
)


def _append_to_comp(code: str):
    try:
        tree = ast.parse(code)
    except SyntaxError:
        return None
    tr = _AppendToComprehension()
    new_tree = tr.visit(tree)
    if not tr.applied:
        return None
    ast.fix_missing_locations(new_tree)
    try:
        return ast.unparse(new_tree)
    except Exception:
        return None


class _DedupPreserveOrder(ast.NodeTransformer):
    """`seen = []` + `for x in it: if x not in seen: seen.append(x)` -> `seen = list(dict.fromkeys(it))`."""

    def __init__(self):
        self.applied = 0

    def visit_FunctionDef(self, node):
        new_body = []
        i = 0
        body = node.body
        while i < len(body):
            stmt = body[i]
            nxt = body[i + 1] if i + 1 < len(body) else None
            if (isinstance(stmt, ast.Assign) and nxt is not None
                    and isinstance(nxt, ast.For) and len(stmt.targets) == 1
                    and isinstance(stmt.targets[0], ast.Name)
                    and isinstance(stmt.value, ast.List) and not stmt.value.elts
                    and isinstance(nxt.target, ast.Name)
                    and len(nxt.body) == 1 and isinstance(nxt.body[0], ast.If)
                    and not nxt.body[0].orelse and len(nxt.body[0].body) == 1):
                target_id = stmt.targets[0].id
                loop_var = nxt.target.id
                if_node = nxt.body[0]
                test = if_node.test
                body_call = if_node.body[0]
                is_not_in = (
                    isinstance(test, ast.Compare)
                    and isinstance(test.left, ast.Name) and test.left.id == loop_var
                    and len(test.ops) == 1 and isinstance(test.ops[0], ast.NotIn)
                    and len(test.comparators) == 1
                    and isinstance(test.comparators[0], ast.Name) and test.comparators[0].id == target_id
                )
                is_append = (
                    isinstance(body_call, ast.Expr)
                    and isinstance(body_call.value, ast.Call)
                    and isinstance(body_call.value.func, ast.Attribute)
                    and body_call.value.func.attr == "append"
                    and isinstance(body_call.value.func.value, ast.Name)
                    and body_call.value.func.value.id == target_id
                    and len(body_call.value.args) == 1
                    and isinstance(body_call.value.args[0], ast.Name)
                    and body_call.value.args[0].id == loop_var
                )
                if is_not_in and is_append:
                    repl = ast.parse(f"{target_id} = list(dict.fromkeys({ast.unparse(nxt.iter)}))").body[0]
                    ast.copy_location(repl, stmt)
                    ast.fix_missing_locations(repl)
                    new_body.append(repl)
                    self.applied += 1
                    i += 2
                    continue
            new_body.append(stmt)
            i += 1
        node.body = new_body
        self.generic_visit(node)
        return node


def _dedup_preserve_order(code: str):
    try:
        tree = ast.parse(code)
    except SyntaxError:
        return None
    tr = _DedupPreserveOrder()
    new_tree = tr.visit(tree)
    if not tr.applied:
        return None
    ast.fix_missing_locations(new_tree)
    try:
        return ast.unparse(new_tree)
    except Exception:
        return None


def _c_accumulate(code: str):
    """C: laço de acumulação simples vira a mesma coisa com o corpo em uma linha."""
    if not _C_LOOP.search(code):
        return None
    return _C_LOOP.sub(
        lambda m: (f"{m.group(1)}{m.group(2)} = 0;\n"
                   f"{m.group(3)}for (int {m.group(4)} = 0; {m.group(4)} < {m.group(5)}; "
                   f"{m.group(4)}++) {m.group(2)} += {m.group(6)};"),
        code, count=1)


def _c_restrict(code: str):
    """C: adiciona __restrict__ a ponteiros de funções para habilitar vetorização SIMD."""
    if "__restrict__" in code or "restrict" in code:
        return None
    pattern = r"(\b(?:float|double|int|long\s+long|uint32_t|int64_t)\s*\*\s*)(\w+)"
    new_code, count = re.subn(pattern, r"\1__restrict__ \2", code)
    return new_code if count > 0 else None


def _cpp_fast_io(code: str):
    """C++: injeta desativação de sincronia de I/O em códigos com cin/cout."""
    if "sync_with_stdio" in code:
        return None
    if "cin" not in code and "cout" not in code:
        return None
    m = re.search(r"(int\s+main\s*\([^)]*\)\s*\{)", code)
    if not m:
        return None
    injection = "\n    std::ios_base::sync_with_stdio(false);\n    std::cin.tie(NULL);"
    return code[:m.end()] + injection + code[m.end():]


def _cpp_avoid_endl_flush(code: str):
    """C++: substitui `endl` por `'\\n'` evitando flush síncrono de buffer a cada linha."""
    pattern = r"<<\s*(?:std::)?endl\b"
    if not re.search(pattern, code):
        return None
    new_code = re.sub(pattern, r"<< '\\n'", code)
    return new_code if new_code != code else None


# # MEDIDO em CPython 3.13: append->compreensão rende 1.10x (abaixo do limiar de 1.15),
# porque o interpretador já especializa list.append. Fica desligado por padrão: o banco
# só propõe o que a medição sustenta. Ligue numa runtime onde o número mude.
ENABLE_COMPREHENSION = False


def propose(code: str, lang: str = "python"):
    """Devolve [(nome, código_candidato), ...]. Nunca aplica nada — só propõe."""
    out = []
    l = (lang or "python").lower()
    if l in ("python", "python3"):
        folded = _sum_fold(code)
        if folded and folded != code:
            out.append(("sum_fold", folded))
        ap = _arithmetic_progression_fold(code)
        if ap and ap != code:
            out.append(("arithmetic_progression", ap))
        sq = _sum_of_squares_fold(code)
        if sq and sq != code:
            out.append(("sum_of_squares", sq))
        dd = _dedup_preserve_order(code)
        if dd and dd != code:
            out.append(("dedup_preserve_order", dd))
        if ENABLE_COMPREHENSION:
            comp = _append_to_comp(code)
            if comp and comp != code:
                out.append(("append_to_comprehension", comp))
    elif l in ("c", "cpp"):
        if l == "c":
            loop = _c_accumulate(code)
            if loop and loop != code:
                out.append(("c_accumulate", loop))
            rst = _c_restrict(code)
            if rst and rst != code:
                out.append(("c_restrict", rst))
        fio = _cpp_fast_io(code)
        if fio and fio != code:
            out.append(("cpp_fast_io", fio))
        no_flush = _cpp_avoid_endl_flush(fio or code)
        if no_flush and no_flush != code:
            out.append(("cpp_no_endl_flush", no_flush))
    return out
