"""The `attributes` of an entity: a JSON object, stored as jsonb. The rule a load applies and the check that finds,
before any write, every row a load would refuse."""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any

import pyarrow as pa

from horizon.modules.catalog.domain.errors import InvalidAttributes

FIRST_ROWS = 10  # row numbers a refusal lists, as staging's problems do


@dataclass(frozen=True, slots=True)
class RefusedRows:
    """Rows whose `attributes` the catalog refuses: how many, and the first row numbers (data rows from 0, in the
    file's order). Never a value."""

    rows: int
    first_rows: tuple[int, ...]


def parse_attributes(value: object) -> dict[str, Any]:
    """`value` as a JSON object; null is an empty one. Raises InvalidAttributes."""
    if value is None:
        return {}
    try:
        parsed = json.loads(str(value), parse_constant=_no_constant)
    except (json.JSONDecodeError, ValueError):
        parsed = None
    if not isinstance(parsed, dict):
        raise InvalidAttributes("attributes must be a JSON object, without NaN or Infinity")
    if "\\u0000" in json.dumps(parsed):
        raise InvalidAttributes("attributes must not contain the NUL character")  # jsonb refuses it
    return parsed


def refused_attributes(rows: pa.Table) -> RefusedRows:
    """Every row of `rows` whose `attributes` a load would refuse; none when the column is absent."""
    if "attributes" not in rows.column_names:
        return RefusedRows(0, ())
    refused = [number for number, value in enumerate(rows.column("attributes").to_pylist()) if not _accepted(value)]
    return RefusedRows(len(refused), tuple(refused[:FIRST_ROWS]))


def _accepted(value: object) -> bool:
    try:
        parse_attributes(value)
    except InvalidAttributes:
        return False
    return True


def _no_constant(name: str) -> None:
    raise ValueError(name)
