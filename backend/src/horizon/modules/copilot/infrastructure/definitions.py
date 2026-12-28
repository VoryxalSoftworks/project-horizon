"""Reads the definitions of `packages/semantic-model` (issue #135). The API does it once, when it starts: an invalid or
missing file stops it before it serves, as an invalid setting does."""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping
from pathlib import Path
from typing import Annotated, Literal

import yaml
from pydantic import BaseModel, ConfigDict, StringConstraints, ValidationError

from horizon.core.permissions import Permission
from horizon.modules.copilot.domain.model import (
    KEYS,
    MEASURES,
    Dimension,
    Metric,
    SemanticModel,
    SemanticModels,
    Source,
    Unit,
)

# In a checkout; the API's image has them elsewhere and says where (HORIZON_SEMANTIC_MODEL_DIR).
_CHECKOUT = Path(*Path(__file__).parts[:-7]) / "packages" / "semantic-model"
_FILE = re.compile(r"v([1-9][0-9]*)\.yaml")

Name = Annotated[str, StringConstraints(pattern=r"^[a-z][a-z0-9_]{0,62}$")]
Text = Annotated[str, StringConstraints(min_length=1, max_length=300)]


class InvalidDefinitions(ValueError):
    """The definitions cannot be served. The message names the file."""


class _Entry(BaseModel):
    model_config = ConfigDict(extra="forbid")


class _Metric(_Entry):
    name: Name
    source: Source
    column: str
    aggregate: Literal["sum"]
    unit: Unit
    permission: Permission
    description: Text


class _Dimension(_Entry):
    name: Name
    column: str
    description: Text


class _File(_Entry):
    version: int
    metrics: list[_Metric]
    dimensions: list[_Dimension]


def load_models(directory: Path | None = None) -> SemanticModels:
    """Every version in `directory`, by its number. Raises `InvalidDefinitions`."""
    directory = directory or _CHECKOUT
    found = {}
    for path in sorted(directory.glob("*.yaml")):
        name = _FILE.fullmatch(path.name)
        if name is None:
            raise InvalidDefinitions(f"{path}: a file of definitions is named v<version>.yaml")
        found[int(name[1])] = _model(path, int(name[1]))
    if not found:
        raise InvalidDefinitions(f"no semantic model in {directory} (HORIZON_SEMANTIC_MODEL_DIR)")
    return found


def _model(path: Path, version: int) -> SemanticModel:
    try:
        read = _File.model_validate(yaml.safe_load(path.read_text(encoding="utf-8")))
    except (ValidationError, yaml.YAMLError) as error:
        raise InvalidDefinitions(f"{path}: {error}") from error
    if read.version != version:
        raise InvalidDefinitions(f"{path}: the file says version {read.version}")
    for metric in read.metrics:
        if metric.column not in MEASURES[metric.source]:
            raise InvalidDefinitions(f"{path}: {metric.source} has no column {metric.column} to add up")
    for dimension in read.dimensions:
        if not any(dimension.column in keys for keys in KEYS.values()):
            raise InvalidDefinitions(f"{path}: no source has a key {dimension.column}")
    names = [*(one.name for one in read.metrics), *(one.name for one in read.dimensions)]
    if repeated := sorted({name for name in names if names.count(name) > 1}):
        raise InvalidDefinitions(f"{path}: defined twice: {', '.join(repeated)}")
    return SemanticModel(
        version,
        _by_name(Metric(one.name, one.source, one.column, one.unit, one.permission) for one in read.metrics),
        _by_name(Dimension(one.name, one.column) for one in read.dimensions),
    )


def _by_name[T: (Metric, Dimension)](entries: Iterable[T]) -> Mapping[str, T]:
    return {one.name: one for one in entries}
