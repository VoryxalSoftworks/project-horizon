"""Create a backend module from the template: `make module NAME=<name>`.

Copies `backend/templates/module/` (the layout of docs/03-engineering/repository-structure.md §2) to
`backend/src/horizon/modules/<name>/`, filling in the module name. It fills an empty placeholder package
(only `__init__.py`) and refuses to touch a module that already has code. Standard library only.
"""

from __future__ import annotations

import argparse
import ast
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
TEMPLATE = ROOT / "backend/templates/module"
MODULES = ROOT / "backend/src/horizon/modules"
NAME = re.compile(r"^[a-z][a-z0-9_]*$")
SUFFIX = ".tmpl"


class ModuleError(Exception):
    pass


def class_name(module: str) -> str:
    return "".join(part.capitalize() for part in module.split("_"))


def render(text: str, module: str) -> str:
    return text.replace("{{module}}", module).replace("{{Module}}", class_name(module))


def is_placeholder(target: Path) -> bool:
    """True if the directory holds only an `__init__.py` with at most a docstring (and caches)."""
    names = {p.name for p in target.iterdir()} - {"__pycache__"}
    if not names <= {"__init__.py"}:
        return False
    init = target / "__init__.py"
    body = ast.parse(init.read_text(encoding="utf-8")).body if init.exists() else []
    return not body or (len(body) == 1 and ast.get_docstring(ast.Module(body=body, type_ignores=[])) is not None)


def create_module(module: str, modules: Path = MODULES, template: Path = TEMPLATE) -> list[Path]:
    """Write the module and return the files created."""
    if not NAME.match(module):
        raise ModuleError(f"module name must be snake_case ({NAME.pattern}): {module!r}")
    target = modules / module
    if target.exists() and not is_placeholder(target):
        raise ModuleError(f"{target} already has code; refusing to overwrite it")
    created = []
    for source in sorted(template.rglob(f"*{SUFFIX}")):
        destination = target / source.relative_to(template).with_suffix("")
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.write_text(render(source.read_text(encoding="utf-8"), module), encoding="utf-8", newline="\n")
        created.append(destination)
    return created


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="tools/new_module.py", description=__doc__.splitlines()[0])
    parser.add_argument("name", help="snake_case module name, e.g. pricing")
    parser.add_argument("--modules", type=Path, default=MODULES, help="modules package directory")
    args = parser.parse_args(argv)
    try:
        created = create_module(args.name, args.modules)
    except ModuleError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    print(f"created {len(created)} files in {args.modules / args.name}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
