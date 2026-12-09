import re

PATTERN = re.compile(
    r"total\s*=\s*0\s*\n\s*for\s+(\w+)\s+in\s+range\(1,\s*(\d+)\):\s*\n\s*total\s*\+=\s*\1\s*\*\s*\1"
)


def match(code: str) -> bool:
    return bool(PATTERN.search(code))


def apply(code: str) -> str:
    def replacer(m):
        limit = int(m.group(2)) - 1
        return f"n = {limit}\n    total = (n * (n + 1) * (2 * n + 1)) // 6"

    return PATTERN.sub(replacer, code)
