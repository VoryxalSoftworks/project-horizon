"""Print the Makefile targets that carry a `## description`, for `make help`.

Plain Python instead of grep/awk so `make help` works the same on Windows, macOS and Linux.
"""

from __future__ import annotations

import re
import sys
from pathlib import Path


def targets(makefile: str) -> list[tuple[str, str]]:
    return re.findall(r"^([a-z][\w-]*):[^=\n]*?## (.+)$", makefile, re.M)


def main(argv: list[str]) -> int:
    path = Path(argv[0] if argv else "Makefile")
    found = targets(path.read_text(encoding="utf-8"))
    width = max(len(name) for name, _ in found)
    print("Usage: make <target>\n")
    for name, desc in found:
        print(f"  {name.ljust(width)}  {desc}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
