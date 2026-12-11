"""Error codes are part of the API: unique, snake_case, and listed in 09-api-design §3.3, so renaming or dropping
one is a visible change to that table."""

from __future__ import annotations

import importlib
import pkgutil
import re
from pathlib import Path

import horizon
from horizon.core.errors import HorizonError

DOC = Path(__file__).resolve().parents[4] / "docs" / "01-architecture" / "09-api-design.md"


def every_error() -> list[type[HorizonError]]:
    for module in pkgutil.walk_packages(horizon.__path__, "horizon."):
        if not module.name.startswith("horizon.entrypoints"):  # entrypoints build apps when imported
            importlib.import_module(module.name)
    found: list[type[HorizonError]] = []
    pending = [HorizonError]
    while pending:
        error = pending.pop()
        found.append(error)
        pending.extend(error.__subclasses__())
    return found


def documented() -> dict[str, int]:
    section = DOC.read_text(encoding="utf-8").split("### 3.3 Errors", 1)[1].split("\n### ", 1)[0]
    return {code: int(status) for code, status in re.findall(r"^\| `([a-z_]+)` \| (\d{3}) \|", section, re.M)}


def test_codes_are_unique_and_snake_case() -> None:
    codes = [error.code for error in every_error() if "code" in vars(error)]
    assert len(codes) == len(set(codes)), sorted(code for code in codes if codes.count(code) > 1)
    assert all(re.fullmatch(r"[a-z][a-z0-9_]*[a-z0-9]", code) for code in codes)


def test_every_code_is_in_the_api_design_table_with_its_status() -> None:
    codes = {error.code: error.status for error in every_error() if "code" in vars(error)}
    assert documented() == codes


def test_every_error_has_an_http_status_and_title() -> None:
    for error in every_error():
        assert 400 <= error.status <= 599 and error.title, error.__name__
