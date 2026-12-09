import re

TARGET_LANG = "c"
DESCRIPTION = "Reassocia reducao float em 8 acumuladores independentes."

PATTERN = re.compile(
    r"float\s+(\w+)\s*=\s*0\.0f;\s*\n\s*for\s*\(\s*int\s+(\w+)\s*=\s*0\s*;\s*\2\s*<\s*(\w+)\s*;\s*\2\+\+\s*\)"
    r"\s*\n?\s*\1\s*\+=\s*(\w+)\[\2\]\s*\*\s*(\w+)\[\2\]\s*;\s*\n\s*return\s+\1\s*;"
)


def match(code: str) -> bool:
    return bool(PATTERN.search(code))


def apply(code: str) -> str:
    def repl(m):
        acc, i, n, x, y = m.groups()
        lines = [f"float {acc}{k} = 0.f;" for k in range(8)]
        decl = " ".join(lines)
        body = []
        for k in range(8):
            body.append(f"{acc}{k} += {x}[{i}+{k}] * {y}[{i}+{k}];")
        inner = " ".join(body)
        total = f"(({acc}0 + {acc}1) + ({acc}2 + {acc}3)) + (({acc}4 + {acc}5) + ({acc}6 + {acc}7))"
        return (
            f"{decl}\n"
            f"    int {i} = 0;\n"
            f"    for (; {i} + 8 <= {n}; {i} += 8) {{ {inner} }}\n"
            f"    for (; {i} < {n}; {i}++) {acc}0 += {x}[{i}] * {y}[{i}];\n"
            f"    return {total};"
        )

    return PATTERN.sub(repl, code)
