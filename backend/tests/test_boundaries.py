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
# The one benchmark that measures the application (`grid:query`, issue #414), not a model: it starts the whole API.
GRID_BENCHMARK = HORIZON / "benchmarks" / "grid.py"


def _imports(path: Path) -> set[str]:
    return imported_names(path.read_text(encoding="utf-8"), ".".join(path.relative_to(SRC).parent.parts))


def imported_names(source: str, package: str) -> set[str]:
    """Every module the source imports, `from a import b` counted as `a` and `a.b`, relative imports resolved."""
    names: set[str] = set()
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Import):
            names.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            base = node.module or ""
            if node.level:
                parent = package.split(".")[: len(package.split(".")) - node.level + 1]
                base = ".".join([*parent, base] if base else parent)
            names.add(base)
            names.update(f"{base}.{alias.name}" for alias in node.names)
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
                assert name in ("horizon", "horizon.__version__") or _within(name, "horizon.synthetic"), (
                    path.name,
                    name,
                )


def test_the_harness_imports_only_the_engine_the_generator_and_object_storage() -> None:
    # From core, only what reads a dataset from object storage, the platform contract (ADR-0017) and the settings that
    # build it, and the pure rule of a group's range, which the API uses too and may not take from horizon.ml.
    allowed = (
        "horizon.benchmarks",
        "horizon.ml",
        "horizon.synthetic",
        "horizon.core.platform.object_storage",
        "horizon.core.settings",
        "horizon.core.db_roles",
        "horizon.core.ranges",
    )
    for path in _package_files("horizon.benchmarks"):
        if path == GRID_BENCHMARK:
            continue
        for name in _imports(path):
            if _within(name, "horizon"):
                assert name == "horizon" or any(_within(name, a) for a in allowed), (path.name, name)


def test_the_model_benchmarks_start_without_the_application() -> None:
    """Only the `grid` command imports the grid's benchmark, inside its function, never when the harness loads."""
    assert GRID_BENCHMARK.is_file()
    grid = "horizon.benchmarks.grid"
    importers = [path for path in _package_files("horizon.benchmarks") if grid in _imports(path)]
    assert [path.name for path in importers] == ["__main__.py"]
    tree = ast.parse(importers[0].read_text(encoding="utf-8"))
    on_load = ast.Module([node for node in tree.body if not isinstance(node, ast.FunctionDef)], [])
    assert grid not in imported_names(ast.unparse(on_load), "horizon.benchmarks")


def test_import_scan_sees_from_imports_and_relative_imports() -> None:
    assert "horizon.synthetic" in imported_names("from horizon import synthetic", "horizon.modules.demo")
    assert "horizon.benchmarks.runner" in imported_names("from ..benchmarks import runner", "horizon.modules")
    assert "horizon.synthetic.output" in imported_names("from .output import write_dataset", "horizon.synthetic")


def test_tests_import_the_keycloak_realm_through_the_shared_fixture() -> None:
    """Two processes of `pytest -n` importing it at once fail; `local_keycloak` lets one do it (issue #356)."""
    tests = Path(__file__).resolve().parent
    direct = [
        path.name for path in tests.rglob("test_*.py") if ".ensure_" + "realm(" in path.read_text(encoding="utf-8")
    ]
    assert direct == []
