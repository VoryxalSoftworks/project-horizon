"""Column mappings: how one tenant's file layout maps onto a canonical dataset (02-data-platform §2).

A mapping names, for each canonical column, the source column it comes from or a constant, plus how the file
writes dates and decimals. For a fact dataset it also declares the grain: which keys and period one row is. It
is saved per tenant under the dataset and the *header signature*, the set of
the file's column names, so the next file with the same columns reuses it without asking again.
"""

from __future__ import annotations

import hashlib
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import cast

from horizon.core.canonical.contracts import CONTRACTS, Bucket, Grain, InvalidGrain
from horizon.modules.ingestion.domain.errors import InvalidHeader, InvalidMapping

MAX_COLUMN_NAME = 128
MAX_CONSTANT = 256
DECIMAL_SEPARATORS = (".", ",")
# strptime directives a date column may use: day, month, year, and literal separators.
_DATE_FORMAT = re.compile(r"(?:%[dmyYbB]|[-/. ])+")


def normalise_header(names: Sequence[str]) -> tuple[str, ...]:
    """The header's column names, trimmed. Raises `InvalidHeader` for an empty, duplicate (ignoring case) or
    overlong name, since a mapping must name each source column unambiguously."""
    if not names:
        raise InvalidHeader("the header has no columns")
    trimmed = tuple(name.strip() for name in names)
    seen: set[str] = set()
    for position, name in enumerate(trimmed, start=1):
        if not name:
            raise InvalidHeader(f"column {position} has an empty name")
        if len(name) > MAX_COLUMN_NAME:
            raise InvalidHeader(f"column {position} has a name longer than {MAX_COLUMN_NAME} characters")
        if name.casefold() in seen:
            raise InvalidHeader(f"column {position} repeats a name that appears twice")
        seen.add(name.casefold())
    return trimmed


def header_signature(names: Sequence[str]) -> str:
    """A digest of the header's column names, ignoring order, case and padding: files with the same columns
    share it, so a saved mapping is found again."""
    canonical = sorted(name.strip().casefold() for name in names)
    return hashlib.sha256("\x1f".join(canonical).encode()).hexdigest()


@dataclass(frozen=True, slots=True)
class MappingOptions:
    """How the file writes values. Brazilian exports often use `%d/%m/%Y` and a decimal comma."""

    date_format: str = "%Y-%m-%d"
    decimal_separator: str = "."

    def __post_init__(self) -> None:
        if not _DATE_FORMAT.fullmatch(self.date_format) or "%" not in self.date_format:
            raise InvalidMapping("date_format: strptime day, month and year directives with - / . or space")
        if self.decimal_separator not in DECIMAL_SEPARATORS:
            raise InvalidMapping("decimal_separator: '.' or ','")

    def as_dict(self) -> dict[str, str]:
        return {"date_format": self.date_format, "decimal_separator": self.decimal_separator}


@dataclass(frozen=True, slots=True)
class ColumnMapping:
    dataset: str
    columns: Mapping[str, str]  # canonical column → source column
    constants: Mapping[str, str] = field(default_factory=dict)  # canonical column → value for every row
    options: MappingOptions = field(default_factory=MappingOptions)
    grain: Grain | None = None  # what one row of a fact dataset is; none for master data

    def as_dict(self) -> dict[str, object]:
        content: dict[str, object] = {
            "dataset": self.dataset,
            "columns": dict(self.columns),
            "constants": dict(self.constants),
            "options": self.options.as_dict(),
        }
        if self.grain is not None:
            content["grain"] = {"keys": sorted(self.grain.keys), "bucket": self.grain.bucket}
        return content

    @classmethod
    def from_dict(cls, data: Mapping[str, object]) -> ColumnMapping:
        options = data["options"]
        assert isinstance(options, Mapping)
        grain = data.get("grain")  # absent for master data, and in mappings saved before grains were declared
        assert grain is None or isinstance(grain, Mapping)
        return cls(
            dataset=str(data["dataset"]),
            columns=_strings(data["columns"]),
            constants=_strings(data["constants"]),
            options=MappingOptions(**_strings(options)),
            grain=None if grain is None else Grain(frozenset(grain["keys"]), cast(Bucket, grain["bucket"])),
        )


def _strings(value: object) -> dict[str, str]:
    assert isinstance(value, Mapping)
    return {str(k): str(v) for k, v in value.items()}


def check_mapping(mapping: ColumnMapping, header: Sequence[str]) -> None:
    """Raises `InvalidMapping`, listing every problem, unless the mapping fits its dataset and this header:
    known canonical columns, existing source columns, and every required column mapped or set. Raises
    `InvalidGrain` unless a fact dataset declares a grain it can have, and no other dataset declares one."""
    contract = CONTRACTS.get(mapping.dataset)
    if contract is None:
        raise InvalidMapping("unknown dataset")
    problems: list[str] = []
    names = set(contract.names)
    for target in sorted((set(mapping.columns) | set(mapping.constants)) - names):
        problems.append(f"{target}: not a column of {contract.name}")
    for target in sorted(set(mapping.columns) & set(mapping.constants)):
        problems.append(f"{target}: both mapped and set to a constant")
    available = set(header)
    for target, source in sorted(mapping.columns.items()):
        if source not in available:
            problems.append(f"{target}: the file has no column {source}")
    for column in contract.columns:
        if column.required and column.name not in mapping.columns and column.name not in mapping.constants:
            problems.append(f"{column.name}: required, neither mapped nor set")
    for target, value in sorted(mapping.constants.items()):
        if not value.strip() or len(value) > MAX_CONSTANT:
            problems.append(f"{target}: a constant is 1 to {MAX_CONSTANT} characters")
    if problems:
        raise InvalidMapping("; ".join(problems))
    if contract.fact is None and mapping.grain is None:
        return
    if mapping.grain is None:
        raise InvalidGrain(f"a {contract.name} mapping declares its grain: keys and bucket")
    mapping.grain.check(contract)
    assert contract.fact is not None  # check() refuses a grain on any other dataset
    given = set(mapping.columns) | set(mapping.constants)
    for key in contract.fact.keys:
        if key in mapping.grain.keys and key not in given:
            problems.append(f"{key}: in the grain, neither mapped nor set")
        elif key not in mapping.grain.keys and key in given:
            problems.append(f"{key}: mapped or set, but not in the grain")
    if problems:
        raise InvalidMapping("; ".join(problems))
