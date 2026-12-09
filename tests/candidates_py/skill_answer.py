import re

PATTERN = re.compile(
    r"total\s*=\s*0\s*\n\s*for\s+(\w+)\s+in\s+range\(1,\s*(\d+)\):\s*\n\s*if\s+\1\s*%\s*2\s*==\s*0:\s*\n\s*total\s*\+=\s*\1"
)


def match(code: str) -> bool:
    return bool(PATTERN.search(code))


def apply(code: str) -> str:
    def replacer(m):
        upper = int(m.group(2))
        return f"total = sum(range(2, {upper}, 2))"

    return PATTERN.sub(replacer, code)
