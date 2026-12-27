"""Source mappings: which table or view of a customer's database feeds which canonical dataset, column by column (issue
#507, 03-integrations §3.4).

Pure: no I/O. A mapping is data that a Bridge Agent turns into one kind of `SELECT`. It has no field for SQL: names are
plain identifiers, which the agent looks up in the database's own catalogue and quotes, and filter values are sent as
parameters. What it cannot say (a join, a function, an expression) belongs in a view that the customer's DBA makes. It
names its source ("erp") and holds no address, user or password: those stay on the agent's machine.

A mapping gets a new version each time it changes, and a version never changes. Only an approved version reaches the
agent, inside a job plan signed for that agent (`domain.agent_plans`).
"""

from __future__ import annotations

import hashlib
import json
import re
import unicodedata
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from enum import StrEnum
from typing import Any, Literal, cast
from uuid import UUID
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from horizon.core.canonical.contracts import CONTRACTS, INVENTORY_SNAPSHOT, Bucket, Grain
from horizon.modules.ingestion.domain.errors import IngestionError, InvalidMapping
from horizon.modules.ingestion.domain.mapping import ColumnMapping, check_mapping
from horizon.modules.ingestion.domain.snapshots import Window

MAX_MAPPINGS = 200  # of a tenant, paused ones included
MAX_ACTIVE_PER_AGENT = 50
MAX_VERSIONS = 1_000
MAX_BYTES = 16_384  # of a mapping's canonical JSON: 50 of them fit in one answer of the gateway
MAX_FILTERS = 20
MAX_VALUES = 100
MAX_VALUE = 256
MAX_PERIODS = 3_660  # of a batch's window: ten years of days
# Letters (with the accents of Latin-1), digits, `_`, `$` and `#`: no quote, space, dot, comment or separator. The agent
# applies the same expression. A table with another kind of name is read through a view.
IDENTIFIER = re.compile(r"[A-Za-z_À-ÖØ-öø-ÿ][A-Za-z0-9_$#À-ÖØ-öø-ÿ]{0,127}")
SOURCE = re.compile(r"[a-z][a-z0-9_-]{0,31}")
_TIME = re.compile(r"(?:[01][0-9]|2[0-3]):[0-5][0-9]")
# `Area/City`, or UTC: not `Factory`, `localtime` or `right/…`, which another machine may not have.
_ZONE = re.compile(r"UTC|[A-Z][A-Za-z_]+(?:/[A-Za-z0-9_+-]+){1,2}")
_FIRST_DAY = date(1990, 1, 1)
_INT64 = 2**63

ColumnKind = Literal["column", "sum", "constant", "today"]
FilterOp = Literal["eq", "ne", "in", "is_null"]
WatermarkKind = Literal["time", "number"]


class InvalidSourceMapping(IngestionError):
    """The message names each problem and the canonical column or field it is in."""

    code = "invalid_source_mapping"
    status = 422
    title = "Invalid source mapping"


class SourceMappingNotFound(IngestionError):
    code = "source_mapping_not_found"
    status = 404
    title = "Source mapping not found"


class SourceMappingConflict(IngestionError):
    """Another active mapping of the tenant feeds the same dataset and grain: each would replace the other's rows."""

    code = "source_mapping_conflict"
    status = 409
    title = "Dataset already fed by another mapping"


class SourceMappingLimitReached(IngestionError):
    code = "source_mapping_limit_reached"
    status = 409
    title = "Source mapping limit reached"


class JobNotApproved(IngestionError):
    """An agent sent a batch of a mapping, or a version of it, that is not the approved one of that agent. One error for
    every case: it does not say whether the mapping exists."""

    code = "job_not_approved"
    status = 409
    title = "Job not approved"


class InvalidWindow(IngestionError):
    code = "invalid_window"
    status = 422
    title = "Invalid window"


class MappingStatus(StrEnum):
    DRAFT = "draft"  # no version was ever approved
    ACTIVE = "active"  # its approved version is in its agent's plan
    PAUSED = "paused"  # in no plan until a version is approved again


@dataclass(frozen=True, slots=True)
class Relation:
    schema: str
    name: str


@dataclass(frozen=True, slots=True)
class ColumnSource:
    """Where a canonical column comes from: a `column`, the `sum` of one, a `constant`, or `today`, the database's
    current day."""

    kind: ColumnKind
    value: str | None = None  # none for `today`


@dataclass(frozen=True, slots=True)
class Filter:
    """Rows to read: `ne` keeps a null, which is different from any value."""

    column: str
    op: FilterOp
    values: tuple[str | int, ...] = ()


@dataclass(frozen=True, slots=True)
class Watermark:
    """A column that grows with each change of a row. The agent goes back `overlap` (hours of a `time`, units of a
    `number`) from the last mark, for the changes that were committed late."""

    column: str
    kind: WatermarkKind
    overlap: int


@dataclass(frozen=True, slots=True)
class Schedule:
    """Every so many minutes, or once a day at a time of the agent's machine."""

    every_minutes: int | None = None
    daily_at: str | None = None


@dataclass(frozen=True, slots=True)
class Reread:
    """What is read again whatever the watermark says: the last periods on each run, and everything every few days."""

    periods: int
    full_every_days: int


@dataclass(frozen=True, slots=True)
class SourceMapping:
    source: str  # the name the customer's IT gave the database on the agent's machine
    dataset: str
    relation: Relation
    columns: Mapping[str, ColumnSource]  # canonical column → where it comes from
    schedule: Schedule
    filters: tuple[Filter, ...] = ()
    grain: Grain | None = None  # of a fact dataset
    watermark: Watermark | None = None
    history_from: date | None = None  # the first period of demand history to read
    reread: Reread | None = None  # of demand history
    text_dates: bool = False  # dates are text, `YYYYMMDD`
    time_zone: str | None = None  # the calendar on which an instant is a day

    @property
    def feeds(self) -> str:
        """What the mapping feeds: the dataset, and for a fact dataset its grain. One active mapping of a tenant at
        most has each."""
        if self.grain is None:
            return self.dataset
        return f"{self.dataset}:{self.grain.bucket}:{','.join(sorted(self.grain.keys))}"

    @property
    def reads_today(self) -> bool:
        """A stock balance without history: each run reads one day, the current one."""
        return any(one.kind == "today" for one in self.columns.values())

    def column_mapping(self) -> ColumnMapping:
        """How the file that an agent sends for this mapping maps to the dataset: its columns have the canonical
        names, and the constants are not in it."""
        constants = {name: str(one.value) for name, one in self.columns.items() if one.kind == "constant"}
        return ColumnMapping(
            dataset=self.dataset,
            columns={name: name for name in sorted(self.columns) if name not in constants},
            constants=constants,
            grain=self.grain,
        )

    def as_dict(self) -> dict[str, Any]:
        """The mapping as it is stored, and as an agent reads it in its plan. Every field is there, null or not."""
        columns = {name: {"kind": one.kind, "value": one.value} for name, one in sorted(self.columns.items())}
        grain, mark, reread = self.grain, self.watermark, self.reread
        return {
            "source": self.source,
            "dataset": self.dataset,
            "relation": {"schema": self.relation.schema, "name": self.relation.name},
            "columns": columns,
            "filters": [{"column": one.column, "op": one.op, "values": list(one.values)} for one in self.filters],
            "grain": None if grain is None else {"keys": sorted(grain.keys), "bucket": grain.bucket},
            "watermark": None if mark is None else {"column": mark.column, "kind": mark.kind, "overlap": mark.overlap},
            "history_from": None if self.history_from is None else self.history_from.isoformat(),
            "reread": None
            if reread is None
            else {"periods": reread.periods, "full_every_days": reread.full_every_days},
            "schedule": {"every_minutes": self.schedule.every_minutes, "daily_at": self.schedule.daily_at},
            "text_dates": self.text_dates,
            "time_zone": self.time_zone,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> SourceMapping:
        """A stored mapping: what `as_dict` made."""
        grain, mark, reread = data["grain"], data["watermark"], data["reread"]
        return cls(
            source=data["source"],
            dataset=data["dataset"],
            relation=Relation(**data["relation"]),
            columns={name: ColumnSource(**one) for name, one in data["columns"].items()},
            schedule=Schedule(**data["schedule"]),
            filters=tuple(Filter(one["column"], one["op"], tuple(one["values"])) for one in data["filters"]),
            grain=None if grain is None else Grain(frozenset(grain["keys"]), cast(Bucket, grain["bucket"])),
            watermark=None if mark is None else Watermark(**mark),
            history_from=None if data["history_from"] is None else date.fromisoformat(data["history_from"]),
            reread=None if reread is None else Reread(**reread),
            text_dates=data["text_dates"],
            time_zone=data["time_zone"],
        )

    @property
    def sha256(self) -> str:
        return hashlib.sha256(canonical_json(self.as_dict())).hexdigest()


def canonical_json(content: object) -> bytes:
    """The one way to write `content`: what a hash or a signature covers."""
    return json.dumps(content, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False).encode()


@dataclass(frozen=True, slots=True)
class MappingVersion:
    """One version of a mapping. Nothing changes it; an approval only marks it."""

    mapping_id: UUID
    version: int  # 1, 2, 3, … of the mapping
    mapping: SourceMapping
    sha256: str
    created_at: datetime
    approved_at: datetime | None  # the last approval


@dataclass(frozen=True, slots=True)
class JobReport:
    """How an agent's last run of a mapping went: a code and dates, never a value or a message of the database."""

    code: str  # `ok`, or why it sent nothing
    version: int
    at: datetime
    database_code: str | None = None  # the database's own error number
    read_through: date | None = None  # the last period whose rows are committed


@dataclass(frozen=True, slots=True)
class SourceMappingInfo:
    id: UUID
    name: str
    agent_id: UUID
    dataset: str
    status: MappingStatus
    latest_version: int
    approved_version: int | None  # the one its agent runs while the mapping is active
    created_at: datetime
    last_run: JobReport | None = None


@dataclass(frozen=True, slots=True)
class Job:
    """What an agent says a batch is of: the version it ran, and for a fact dataset the periods that it read."""

    mapping_id: UUID
    version: int
    window: Window | None


def check_name(name: str) -> str:
    name = name.strip()
    if not 1 <= len(name) <= 128 or any(unicodedata.category(char)[0] == "C" for char in name):
        raise InvalidSourceMapping("name: 1 to 128 printable characters")
    return name


def check_source_mapping(mapping: SourceMapping) -> None:
    """Raises `InvalidSourceMapping` with every problem, or `InvalidGrain`, unless an agent can run the mapping and what
    it sends fits the dataset."""
    contract = CONTRACTS.get(mapping.dataset)
    if contract is None:
        raise InvalidSourceMapping("dataset: unknown")
    problems = [*_names(mapping), *_filters(mapping.filters), *_schedule(mapping.schedule)]
    problems += _master(mapping) if contract.fact is None else _fact(mapping)
    if mapping.time_zone is not None and not _is_zone(mapping.time_zone):
        problems.append("time_zone: not an IANA time zone")
    if len(canonical_json(mapping.as_dict())) > MAX_BYTES:
        problems.append(f"a mapping takes at most {MAX_BYTES} bytes")
    if problems:
        raise InvalidSourceMapping("; ".join(problems))
    try:
        columns = mapping.column_mapping()
        check_mapping(columns, tuple(columns.columns))
    except InvalidMapping as invalid:
        raise InvalidSourceMapping(str(invalid)) from None


def _names(mapping: SourceMapping) -> list[str]:
    problems = []
    if not SOURCE.fullmatch(mapping.source):
        problems.append("source: 1 to 32 lowercase letters, digits, - or _, a letter first")
    names = [("relation.schema", mapping.relation.schema), ("relation.name", mapping.relation.name)]
    names += [("filters", one.column) for one in mapping.filters]
    if mapping.watermark is not None:
        names.append(("watermark", mapping.watermark.column))
    for target, one in sorted(mapping.columns.items()):
        if one.kind in ("column", "sum"):
            names.append((target, one.value or ""))
        elif one.kind == "today" and one.value is not None:
            problems.append(f"{target}: today takes no value")
        elif one.kind == "constant" and (one.value is None or not _is_plain(one.value)):
            problems.append(f"{target}: a constant is 1 to {MAX_VALUE} printable characters")
    problems += [
        f"{place}: a name has letters, digits, _, $ and # only, at most 128; read other names through a view"
        for place, name in names
        if not IDENTIFIER.fullmatch(name)
    ]
    return problems


def _filters(filters: tuple[Filter, ...]) -> list[str]:
    problems = []
    if len(filters) > MAX_FILTERS:
        problems.append(f"filters: at most {MAX_FILTERS}")
    for one in filters:
        if one.op == "is_null":
            fits = not one.values
        else:
            fits = 1 <= len(one.values) <= (MAX_VALUES if one.op == "in" else 1)
        if not fits:
            problems.append(f"filters: {one.op} has the wrong number of values")
        for value in one.values:
            if isinstance(value, str):
                plain = len(value) <= MAX_VALUE and all(unicodedata.category(char)[0] != "C" for char in value)
            else:
                plain = type(value) is int and -_INT64 <= value < _INT64
            if not plain:
                problems.append(f"filters: a value is a whole number or at most {MAX_VALUE} printable characters")
        if len({type(value) for value in one.values}) > 1:
            problems.append("filters: the values of one filter are all text or all numbers")
    return problems


def _schedule(schedule: Schedule) -> list[str]:
    if (schedule.every_minutes is None) == (schedule.daily_at is None):
        return ["schedule: every_minutes or daily_at"]
    if schedule.every_minutes is not None and not 15 <= schedule.every_minutes <= 1_440:
        return ["schedule: every_minutes is 15 to 1440"]
    if schedule.daily_at is not None and not _TIME.fullmatch(schedule.daily_at):
        return ["schedule: daily_at is HH:MM"]
    return []


def _master(mapping: SourceMapping) -> list[str]:
    """Master data replaces the whole list, so it is always read whole: no watermark, no periods."""
    problems = [
        f"{target}: a column or a constant"
        for target, one in sorted(mapping.columns.items())
        if one.kind not in ("column", "constant")
    ]
    for field in ("watermark", "history_from", "reread", "grain"):
        if getattr(mapping, field) is not None:
            problems.append(f"{field}: only for a dataset with periods")
    return problems


def _fact(mapping: SourceMapping) -> list[str]:
    """The agent groups the rows by the grain: a number is a sum, and anything else is in the grain or a constant."""
    contract = CONTRACTS[mapping.dataset]
    assert contract.fact is not None
    if mapping.grain is None:
        return ["grain: required for a dataset with periods"]
    period = contract.fact.period
    allowed: dict[str, tuple[ColumnKind, ...]] = {period: ("column", "today")}
    allowed |= {key: ("column", "constant") for key in contract.fact.keys}
    allowed |= {one.name: ("sum",) for one in contract.columns if one.type == "float64"}
    problems = [
        f"{target}: {' or '.join(allowed.get(target, ('constant',)))}"
        for target, one in sorted(mapping.columns.items())
        if target in contract.names and one.kind not in allowed.get(target, ("constant",))
    ]
    today = period in mapping.columns and mapping.columns[period].kind == "today"
    if today and (contract is not INVENTORY_SNAPSHOT or mapping.grain.bucket != "day"):
        problems.append(f"{period}: today is for a stock balance by day")
    if today:
        problems += [
            f"{field}: not for the balance of today"
            for field in ("watermark", "history_from", "reread")
            if getattr(mapping, field) is not None
        ]
        return problems
    if contract is not INVENTORY_SNAPSHOT and "quantity" not in mapping.columns:
        problems.append("quantity: required")
    if mapping.history_from is None:
        problems.append("history_from: required, the first period to read")
    elif not _FIRST_DAY <= mapping.history_from or not starts_period(mapping.history_from, mapping.grain.bucket):
        problems.append("history_from: the first day of a period, from 1990 on")
    if mapping.reread is None:
        problems.append("reread: required")
    elif not (1 <= mapping.reread.periods <= 366 and 1 <= mapping.reread.full_every_days <= 31):
        problems.append("reread: 1 to 366 periods, and everything every 1 to 31 days")
    if mapping.watermark is not None and not 0 <= mapping.watermark.overlap < 2**31:
        problems.append("watermark: the overlap is 0 or more")
    return problems


def starts_period(day: date, bucket: Bucket) -> bool:
    return {"day": True, "week": day.weekday() == 0, "month": day.day == 1}[bucket]


def check_window(mapping: SourceMapping, window: Window | None, *, now: datetime) -> None:
    """Raise `InvalidWindow` unless a batch of `mapping` can cover `window`: whole periods of its grain, none before the
    mapping's first one, and none that starts after today."""
    if mapping.grain is None:
        if window is not None:
            raise InvalidWindow("master data has no window")
        return
    if window is None:
        raise InvalidWindow("a batch of a dataset with periods says which it covers")
    bucket = mapping.grain.bucket
    if window.last < window.first or not (starts_period(window.first, bucket) and starts_period(window.last, bucket)):
        raise InvalidWindow(f"a window goes from the first day of a {bucket} to that of the same or a later one")
    if (window.last - window.first).days >= MAX_PERIODS * {"day": 1, "week": 7, "month": 28}[bucket]:
        raise InvalidWindow(f"a window has at most {MAX_PERIODS} periods")
    # The day of the database that was read may be a day ahead of UTC's.
    if window.last > now.astimezone(UTC).date() + timedelta(days=1):
        raise InvalidWindow("the window ends in the future")
    if mapping.reads_today and (
        window.first != window.last or window.last < now.astimezone(UTC).date() - timedelta(days=1)
    ):
        raise InvalidWindow("the balance of today has a window of that one day")
    if mapping.history_from is not None and window.first < mapping.history_from:
        raise InvalidWindow("the window starts before the mapping's history_from")


def _is_plain(value: str) -> bool:
    return 1 <= len(value) <= MAX_VALUE and all(unicodedata.category(char)[0] != "C" for char in value)


def _is_zone(name: str) -> bool:
    if not _ZONE.fullmatch(name):
        return False
    try:
        ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError, OSError):
        return False
    return True
