"""`tools/new_module.py`: modules start from the §2 template (issue #71). Standard library and pytest only."""

from __future__ import annotations

import re
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "tools"))

import new_module  # noqa: E402

SECTION_2_LAYOUT = {
    "__init__.py",
    "api.py",
    "events.py",
    "domain/__init__.py",
    "domain/errors.py",
    "application/__init__.py",
    "infrastructure/__init__.py",
    "http/__init__.py",
    "http/router.py",
    "workflows/__init__.py",
    "tests/__init__.py",
    "tests/test_api.py",
}


def layout(module_dir: Path) -> set[str]:
    return {p.relative_to(module_dir).as_posix() for p in module_dir.rglob("*") if p.is_file()}


def test_section_2_lists_every_template_directory() -> None:
    section = re.search(r"## 2\. Module layout.*?```\n(.*?)```", (ROOT / "docs/03-engineering/repository-structure.md").read_text(encoding="utf-8"), re.S)
    assert section
    documented = set(re.findall(r"(?:├── |└── )(\w+)/", section.group(1)))
    template_dirs = {p.name for p in new_module.TEMPLATE.iterdir() if p.is_dir()}
    assert template_dirs == documented


def test_creates_the_section_2_layout_with_the_name_filled_in(tmp_path: Path) -> None:
    new_module.create_module("demand_sensing", tmp_path)

    module_dir = tmp_path / "demand_sensing"
    assert layout(module_dir) == SECTION_2_LAYOUT
    errors = (module_dir / "domain/errors.py").read_text(encoding="utf-8")
    assert "class DemandSensingError(HorizonError)" in errors
    assert 'code = "demand_sensing_error"' in errors
    assert not any("{{" in p.read_text(encoding="utf-8") for p in module_dir.rglob("*.py"))


@pytest.mark.parametrize("init", ["", '"""The pricing module. Its template arrives later."""\n'])
def test_fills_an_empty_placeholder_package(tmp_path: Path, init: str) -> None:
    (tmp_path / "pricing").mkdir()
    (tmp_path / "pricing/__init__.py").write_text(init, encoding="utf-8")

    new_module.create_module("pricing", tmp_path)

    assert layout(tmp_path / "pricing") == SECTION_2_LAYOUT


def test_refuses_a_package_init_with_code(tmp_path: Path) -> None:
    (tmp_path / "pricing").mkdir()
    (tmp_path / "pricing/__init__.py").write_text('"""Doc."""\nVALUE = 1\n', encoding="utf-8")

    with pytest.raises(new_module.ModuleError, match="already has code"):
        new_module.create_module("pricing", tmp_path)


def test_refuses_to_overwrite_a_module_with_code(tmp_path: Path) -> None:
    (tmp_path / "pricing").mkdir()
    (tmp_path / "pricing/api.py").write_text("x = 1\n", encoding="utf-8")

    with pytest.raises(new_module.ModuleError, match="already has code"):
        new_module.create_module("pricing", tmp_path)
    assert (tmp_path / "pricing/api.py").read_text(encoding="utf-8") == "x = 1\n"


@pytest.mark.parametrize("name", ["Pricing", "1pricing", "pri-cing", "../escape", ""])
def test_rejects_names_that_are_not_snake_case(tmp_path: Path, name: str) -> None:
    with pytest.raises(new_module.ModuleError, match="snake_case"):
        new_module.create_module(name, tmp_path)
    assert list(tmp_path.iterdir()) == []


def test_cli_reports_errors_with_a_nonzero_exit(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert new_module.main(["Bad", "--modules", str(tmp_path)]) == 1
    assert "snake_case" in capsys.readouterr().err
    assert new_module.main(["good", "--modules", str(tmp_path)]) == 0


def test_make_module_runs_the_generator() -> None:
    makefile = (ROOT / "Makefile").read_text(encoding="utf-8")
    recipe = re.search(r"^module:.*\n((?:\t.*\n)+)", makefile, re.M)
    assert recipe and "tools/new_module.py $(NAME)" in recipe.group(1)
