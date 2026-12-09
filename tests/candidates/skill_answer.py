import re

TARGET_LANG = "c"
DESCRIPTION = "Funde duas passagens de acumulacao adjacentes com os mesmos limites em uma so."

PATTERN = re.compile(
    r"for\s*\(\s*int\s+(\w+)\s*=\s*0\s*;\s*\1\s*<\s*(\w+)\s*;\s*\1\+\+\s*\)"
    r"\s*(\w+)\s*\+=\s*(\w+)\[\1\]\s*;"
    r"\s*\n\s*for\s*\(\s*int\s+\1\s*=\s*0\s*;\s*\1\s*<\s*\2\s*;\s*\1\+\+\s*\)"
    r"\s*(\w+)\s*\+=\s*(\w+)\[\1\]\s*;"
)


def match(code: str) -> bool:
    return bool(PATTERN.search(code))


def apply(code: str) -> str:
    def repl(m):
        i, n, acc1, arr1, acc2, arr2 = m.groups()
        return (
            f"for (int {i} = 0; {i} < {n}; {i}++) "
            f"{{ {acc1} += {arr1}[{i}]; {acc2} += {arr2}[{i}]; }}"
        )

    return PATTERN.sub(repl, code)
