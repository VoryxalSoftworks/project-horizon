"""The definitions of `packages/semantic-model` (issue #135): what loads, what is refused, and what a released version
keeps."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any

import pytest
import yaml

from horizon.core.settings import load_settings
from horizon.entrypoints.api import create_app
from horizon.modules.copilot.domain.model import KEYS, MEASURES
from horizon.modules.copilot.infrastructure.definitions import InvalidDefinitions, load_models

DEFINITIONS = Path(*Path(__file__).parts[:-7]) / "packages" / "semantic-model"
FROZEN = DEFINITIONS / "frozen.json"


def released() -> dict[str, Any]:
    found: dict[str, Any] = yaml.safe_load((DEFINITIONS / "v1.yaml").read_text(encoding="utf-8"))
    return found


def write(directory: Path, content: object, name: str = "v1.yaml") -> Path:
    (directory / name).write_text(yaml.safe_dump(content), encoding="utf-8")
    return directory


def test_the_released_definitions_load() -> None:
    models = load_models()
    assert set(models) == {1}
    assert set(models[1].metrics) == {
        *("forecast_quantity", "demand_quantity", "demand_value"),
        *("stock_on_hand", "stock_in_transit", "stock_on_order"),
    }
    assert set(models[1].dimensions) == {"item", "location", "customer", "channel", "demand_type", "period"}
    # Every column that a source offers has a definition, so none is reachable that nobody named.
    assert {(one.source, one.column) for one in models[1].metrics.values()} == {
        (source, column) for source, columns in MEASURES.items() for column in columns
    }
    assert {one.column for one in models[1].dimensions.values()} == frozenset().union(*KEYS.values())


@pytest.mark.parametrize(
    ("entry", "change"),
    [
        ("metrics", {"sql": "sum(1)"}),
        ("metrics", {"source": "users"}),
        ("metrics", {"column": "quantity"}),  # of another source
        ("metrics", {"column": "forecast) FROM system.users --"}),
        ("metrics", {"aggregate": "any"}),
        ("metrics", {"permission": "everything"}),
        ("metrics", {"name": "Forecast; DROP"}),
        ("metrics", {"name": "demand_value"}),  # defined twice
        ("metrics", {"name": "item"}),  # also a dimension
        ("dimensions", {"column": "tenant_id"}),
        ("dimensions", {"name": "period"}),
    ],
)
def test_an_invalid_definition_is_refused(tmp_path: Path, entry: str, change: dict[str, str]) -> None:
    content = released()
    assert load_models(write(tmp_path, content))
    content[entry][0] |= change
    with pytest.raises(InvalidDefinitions, match="v1.yaml"):
        load_models(write(tmp_path, content))


def test_a_file_is_the_version_its_name_says(tmp_path: Path) -> None:
    with pytest.raises(InvalidDefinitions, match="says version 1"):
        load_models(write(tmp_path, released(), "v2.yaml"))
    (tmp_path / "v2.yaml").unlink()
    with pytest.raises(InvalidDefinitions, match="is named"):
        load_models(write(tmp_path, released(), "draft.yaml"))


def test_two_versions_are_served_together(tmp_path: Path) -> None:
    write(tmp_path, released())
    write(tmp_path, released() | {"version": 2}, "v2.yaml")
    assert set(load_models(tmp_path)) == {1, 2}


def test_the_api_does_not_start_without_its_definitions(tmp_path: Path) -> None:
    settings = load_settings().model_copy(update={"semantic_model_dir": tmp_path})
    with pytest.raises(InvalidDefinitions, match="HORIZON_SEMANTIC_MODEL_DIR"):
        create_app(settings, readiness_checks={})


def digests() -> dict[str, str]:
    """What each definition means: all of it but its description."""
    found = {}
    for path in sorted(DEFINITIONS.glob("v*.yaml")):
        content = yaml.safe_load(path.read_text(encoding="utf-8"))
        for one in (*content["metrics"], *content["dimensions"]):
            meaning = json.dumps({key: value for key, value in one.items() if key != "description"}, sort_keys=True)
            found[f"{path.stem}.{one['name']}"] = hashlib.sha256(meaning.encode()).hexdigest()[:16]
    return found


def test_a_released_definition_never_changes() -> None:
    frozen, now = json.loads(FROZEN.read_text(encoding="utf-8")), digests()
    changed = sorted(name for name, digest in frozen.items() if now.get(name) != digest)
    assert not changed, f"{changed} are released and changed or went: make the change in a new version"
    new = {name: digest for name, digest in now.items() if name not in frozen}
    assert not new, f"add the new definitions to {FROZEN.name}: {json.dumps(new, indent=2)}"
