"""Import boundaries of the development tools.

`horizon.synthetic` (the demand generator) and `horizon.benchmarks` (the benchmark harness) are development
tools: production code never imports them. Their libraries are in dependency groups the API image does not
install, so such an import would also fail at runtime.
"""

import ast
from pathlib import Path

SRC = Path(__file__).resolve().parents[1] / "src"
HORIZON = SRC / "horizon"
DEV_TOOLS = ("horizon.synthetic", "horizon.benchmarks")


def _imports(path: Path) -> set[str]:
    names: set[str] = set()
    for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"), filename=str(path))):
        if isinstance(node, ast.Import):
            names.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module and node.level == 0:
            names.add(node.module)
    return names


def _within(name: str, package: str) -> bool:
    return name == package or name.startswith(package + ".")


def _package_files(package: str) -> list[Path]:
    return sorted((SRC / package.replace(".", "/")).rglob("*.py"))


def test_production_code_never_imports_a_development_tool() -> None:
    tool_dirs = {SRC / tool.replace(".", "/") for tool in DEV_TOOLS}
    offenders = [
        f"{path.relative_to(SRC)} imports {name}"
        for path in SRC.rglob("*.py")
        if not any(directory in path.parents for directory in tool_dirs)
        for name in _imports(path)
        if any(_within(name, tool) for tool in DEV_TOOLS)
    ]
    assert not offenders, offenders


def test_the_generator_imports_no_module_or_core() -> None:
    for path in _package_files("horizon.synthetic"):
        for name in _imports(path):
            if _within(name, "horizon"):
                # `horizon` itself only for __version__.
                assert name == "horizon" or _within(name, "horizon.synthetic"), (path.name, name)


def test_the_harness_imports_only_the_engine_and_the_generator() -> None:
    allowed = ("horizon.benchmarks", "horizon.ml", "horizon.synthetic")
    for path in _package_files("horizon.benchmarks"):
        for name in _imports(path):
            if _within(name, "horizon"):
                assert name == "horizon" or any(_within(name, a) for a in allowed), (path.name, name)
