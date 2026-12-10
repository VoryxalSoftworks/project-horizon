"""The generator is a development tool: production code never imports it.

Its dependencies (numpy, pyarrow) are in the `synthetic` dependency group, which the API image does not
install, so an import from production code would also fail at runtime.
"""

import ast
from pathlib import Path

SRC = Path(__file__).resolve().parents[2] / "src"
PACKAGE = "horizon.synthetic"


def _imports(path: Path) -> set[str]:
    names: set[str] = set()
    for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"), filename=str(path))):
        if isinstance(node, ast.Import):
            names.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module and node.level == 0:
            names.add(node.module)
    return names


def test_production_code_never_imports_the_generator() -> None:
    offenders = [
        str(path.relative_to(SRC))
        for path in SRC.rglob("*.py")
        if "synthetic" not in path.relative_to(SRC).parts[:2]
        and any(name == PACKAGE or name.startswith(PACKAGE + ".") for name in _imports(path))
    ]
    assert not offenders, f"production code imports {PACKAGE}: {offenders}"


def test_the_generator_imports_no_module_or_core() -> None:
    package = SRC / "horizon" / "synthetic"
    allowed = ("horizon.synthetic", "horizon")  # `horizon` only for __version__
    for path in package.rglob("*.py"):
        for name in _imports(path):
            if name.startswith("horizon"):
                assert name in allowed or name.startswith("horizon.synthetic."), (path.name, name)
