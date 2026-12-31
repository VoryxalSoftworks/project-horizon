"""Every way to start a forecast run goes through the caps (issue #284): a start needs a `RunPlace`, and one function
makes them."""

from __future__ import annotations

import ast
import inspect
from pathlib import Path

from horizon.modules.forecasting.domain.run_places import RunPlace
from horizon.modules.forecasting.workflows.starter import start_forecast_run

SOURCE = Path(inspect.getfile(RunPlace)).parents[4]  # src
FORECASTING = "horizon/modules/forecasting"


def uses(name: str) -> dict[str, int]:
    """The files of the backend that call `name`, and how often."""
    found: dict[str, int] = {}
    for path in SOURCE.rglob("*.py"):
        relative = path.relative_to(SOURCE).as_posix()
        if "/tests/" in relative:
            continue
        for call in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if isinstance(call, ast.Call) and name in (getattr(call.func, "id", ""), getattr(call.func, "attr", "")):
                found[relative] = found.get(relative, 0) + 1
    return found


def test_every_start_takes_a_place() -> None:
    assert inspect.signature(start_forecast_run).parameters["place"].default is inspect.Parameter.empty
    assert uses("RunPlace") == {f"{FORECASTING}/application/run_places.py": 1}
    assert uses("start_in_place") == {
        f"{FORECASTING}/application/run_requests.py": 1,  # the API, and a trial's first run
        f"{FORECASTING}/application/schedules.py": 1,
    }
    assert set(uses("start_forecast_run")) == {
        f"{FORECASTING}/http/router.py",
        f"{FORECASTING}/workflows/first_run.py",
        "horizon/entrypoints/scheduler.py",
    }


def test_only_that_start_names_the_workflow() -> None:
    kind = "horizon/modules/forecasting/workflows/starter.py"
    named = [
        path.relative_to(SOURCE).as_posix()
        for path in SOURCE.rglob("*.py")
        for call in ast.walk(ast.parse(path.read_text(encoding="utf-8")))
        if isinstance(call, ast.Call)
        and getattr(call.func, "id", "") == "start_tenant_workflow"
        and any(isinstance(one, ast.Name) and one.id == "RUN_KIND" for one in call.args)
    ]
    assert named == [kind]
