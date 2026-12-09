import re

TARGET_LANG = "c"
DESCRIPTION = "Reassocia reducao float em 4 acumuladores independentes para destravar SIMD."

PATTERN = re.compile(
    r"float\s+(\w+)\s*=\s*0\.0f;\s*\n\s*for\s*\(\s*int\s+(\w+)\s*=\s*0\s*;\s*\2\s*<\s*(\w+)\s*;\s*\2\+\+\s*\)\s*\n?\s*\1\s*\+=\s*(\w+)\[\2\]\s*\*\s*(\w+)\[\2\]\s*;\s*\n\s*return\s+\1\s*;"
)


def match(code: str) -> bool:
    return bool(PATTERN.search(code))


def apply(code: str) -> str:
    def repl(m):
        acc, i, n, a, b = m.groups()
        return (
            f"float {acc}0 = 0.f, {acc}1 = 0.f, {acc}2 = 0.f, {acc}3 = 0.f;\n"
            f"    int {i} = 0;\n"
            f"    for (; {i} + 4 <= {n}; {i} += 4) {{\n"
            f"        {acc}0 += {a}[{i}] * {b}[{i}]; {acc}1 += {a}[{i}+1] * {b}[{i}+1];\n"
            f"        {acc}2 += {a}[{i}+2] * {b}[{i}+2]; {acc}3 += {a}[{i}+3] * {b}[{i}+3];\n"
            f"    }}\n"
            f"    for (; {i} < {n}; {i}++) {acc}0 += {a}[{i}] * {b}[{i}];\n"
            f"    return ({acc}0 + {acc}1) + ({acc}2 + {acc}3);"
        )

    return PATTERN.sub(repl, code)
