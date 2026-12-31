"""The numbers of forecasts and plans under a support access (issue #596, ADR-0034), read from ClickHouse.

This process holds no credential of ClickHouse. For each question PostgreSQL gives a login and a key, in a transaction
that names the record of the read, and only while the access is open. The key is good for a few seconds, for one tenant
and for what the record names. ClickHouse shows nothing without it (`clickhouse_sql/0016_support.sql`).

Before and after each question the same key is tried alone (`_ask`): when it is no longer good, or not yet, an answer
without rows would say that the tenant has none. A key is good for one stretch of time, so what is good before and after
was good in between, on one server or behind an address that keeps to one. And PostgreSQL is asked again before anything
is shown (`Numbers._recorded`).

Nothing here starts work: what is not loaded is said to be so."""

from __future__ import annotations

from collections.abc import AsyncIterator, Mapping, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from typing import Any
from uuid import UUID

from sqlalchemy import RowMapping, select, text

from horizon.core.clickhouse import RETRYABLE, ClickHouse, ClickHouseError, Credentials, Row, Value
from horizon.core.clickhouse_support import KEY_SETTING
from horizon.core.errors import HorizonError
from horizon.core.http.errors import ServingBusy
from horizon.core.http.pagination import decode_cursor, encode_cursor, query_digest
from horizon.core.ranges import DECIMALS
from horizon_console.support_reads import Reader, Record, View, plan_numbers, run_numbers

HISTORY_PAGE = 156  # periods: three years of weeks
KEYS = ("item_code", "location_code", "customer_code", "channel_code", "demand_type")  # as clickhouse_loads.KEYS
_CODES = ", ".join(KEYS)
type Codes = tuple[str, ...]  # of a series, by KEYS; '' where its grain has none


class SupportNumbersNotConfigured(HorizonError):
    """The console has no address of ClickHouse, or the migration job made no login for it."""

    code = "support_numbers_not_configured"
    status = 409
    title = "The console does not reach the numbers"


class SupportNumbersOpening(HorizonError):
    """ClickHouse does not know the access's keys. A worker copies them right after the approval."""

    code = "support_numbers_opening"
    status = 409
    title = "The numbers are being opened"


class SupportNumbersNotLoaded(HorizonError):
    code = "support_numbers_not_loaded"
    status = 409
    title = "The numbers are not loaded"


@dataclass(frozen=True, slots=True)
class FoundSeries:
    loaded_at: datetime | None  # None: the run is not in ClickHouse
    pruned_at: datetime | None  # when its numbers were deleted there
    keys: tuple[str, ...]  # that its series have
    series_id: str | None  # None: it has no series with these codes


@dataclass(frozen=True, slots=True)
class ForecastPeriod:
    period_start: date
    forecast: float
    quantiles: tuple[tuple[float, float], ...]  # level and value, the lowest level first


@dataclass(frozen=True, slots=True)
class SeriesNumbers:
    codes: Codes | None  # None on a page of older history
    model: str | None
    bucket: str
    history: tuple[tuple[date, float | None], ...]  # every period of the page; None where nothing is known
    older: date | None  # where the page before this one ends; None: there is nothing older
    forecast: tuple[ForecastPeriod, ...]


@dataclass(frozen=True, slots=True)
class PlanRow:
    series_id: str
    codes: Codes
    forecast: tuple[float, ...]
    plan: tuple[float, ...]


@dataclass(frozen=True, slots=True)
class PlanPage:
    loaded_at: datetime | None  # None: the plan is not in ClickHouse
    failure_code: str | None  # of the last load that failed for good, and when; it may have been loaded since
    failed_at: datetime | None
    pending: bool  # edits wait to be applied: the numbers are without them
    starts: tuple[date, ...]  # of the periods
    rows: tuple[PlanRow, ...]
    next_cursor: str | None


@dataclass(frozen=True, slots=True)
class Numbers:
    reader: Reader
    clickhouse: ClickHouse | None

    async def find_series(self, run_id: UUID, codes: Codes) -> FoundSeries | None:
        """The run's series with exactly these codes. None for a run that the tenant has not."""
        async with self._recorded(View.RUN_NUMBERS, run_id) as record:
            run = await _one(record, run_numbers, run_id)
            if run is None:
                return None
            loaded = FoundSeries(run["loaded_at"], run["pruned_at"], tuple(run["keys"] or ()), None)
            if not _is_loaded(run):
                return loaded
            hashed = ", ".join(f"{{{key}:String}}" for key in KEYS)
            rows = await self._ask(
                record,
                "SELECT toString(series_id) AS series FROM support_run_forecast "  # noqa: S608 - fixed names
                f"WHERE run_id = {{run:UUID}} AND series_id = cityHash64({hashed}) LIMIT 1",
                {"run": run_id, **dict(zip(KEYS, codes, strict=True))},
            )
        series = str(rows[0]["series"]) if rows else None
        return FoundSeries(loaded.loaded_at, loaded.pruned_at, loaded.keys, series)

    async def series(self, run_id: UUID, series_id: int, before: date | None) -> SeriesNumbers | None:
        """One series: its forecast and the page of its history before it, or, with `before`, only the page before that
        day. None for a run or a series that the tenant has not. Raises `SupportNumbersNotLoaded`."""
        async with self._recorded(View.RUN_NUMBERS, run_id, str(series_id)) as record:
            run = await _one(record, run_numbers, run_id)
            if run is None:
                return None
            if not _is_loaded(run):
                raise SupportNumbersNotLoaded("the run's numbers are not loaded, or were deleted")
            of_series: dict[str, Value] = {"run": run_id, "series": series_id}
            rows: list[Row] = []
            if before is None:
                rows = await self._ask(
                    record,
                    f"SELECT {_CODES}, model, period_start, forecast, quantile_levels, quantiles "  # noqa: S608
                    "FROM support_run_forecast WHERE run_id = {run:UUID} AND series_id = {series:UInt64} "
                    "ORDER BY period_start",
                    of_series,
                )
                if not rows:
                    return None
            until = before or _day(rows[0]["period_start"])
            bucket = str(run["bucket"])
            first = step(until, -HISTORY_PAGE, bucket)
            of_history: dict[str, Value] = {"snapshot": run["snapshot_id"], "series": series_id, "first": first}
            where = (
                "FROM support_run_history WHERE source IN "
                "(SELECT source FROM support_run_files WHERE snapshot_id = {snapshot:UUID}) "
                "AND series_id = {series:UInt64} AND period_start"
            )
            recorded = {
                _day(row["period_start"]): None if row["quantity"] is None else float(str(row["quantity"]))
                for row in await self._ask(
                    record,
                    f"SELECT period_start, sum(quantity) AS quantity {where} >= {{first:Date}} "  # noqa: S608
                    "AND period_start < {until:Date} GROUP BY period_start",
                    of_history | {"until": until},
                )
            }
            [last] = await self._ask(
                record,
                f"SELECT count() AS recorded, max(period_start) AS newest {where} < {{first:Date}}",  # noqa: S608
                of_history,
            )
        older = step(_day(last["newest"]), 1, bucket) if int(str(last["recorded"])) else None
        days = [step(first, place, bucket) for place in range(HISTORY_PAGE)]
        history = [(day, recorded.get(day)) for day in days]
        if older is None:  # what was before the first record is no gap
            history = [(day, value) for day, value in history if recorded and day >= min(recorded)]
        return SeriesNumbers(
            tuple(str(rows[0][key]) for key in KEYS) if rows else None,
            str(rows[0]["model"]) if rows else None,
            bucket,
            tuple(history),
            older,
            tuple(_period(row) for row in rows),
        )

    async def plan(
        self, version_id: UUID, *, item: str | None, from_item: str | None, cursor: str | None, limit: int
    ) -> PlanPage | None:
        """One page of the series of a plan version by their codes, of one `item` or `from_item` on: the forecast of the
        run it was made of, and the plan's number, which has the edits. None for a plan that the tenant has not."""
        digest = query_digest("support-plan-numbers", str(version_id), item or "", from_item or "")
        after = None if cursor is None else tuple(str(one) for one in decode_cursor(cursor, digest, [str] * len(KEYS)))
        async with self._recorded(View.PLAN_NUMBERS, version_id) as record:
            plan = await _one(record, plan_numbers, version_id)
            if plan is None:
                return None
            pending = plan["last_seq"] > plan["applied_seq"]
            failure = plan["failure_code"], plan["failed_at"]
            if plan["loaded_at"] is None:
                return PlanPage(None, *failure, pending, (), (), None)
            table = "support_plan_series_by_code" if plan["by_code"] else "support_plan_series"
            params: dict[str, Value] = {"run": plan["run_id"], "limit": limit + 1}
            within = _within(item, from_item, after, params)
            listed = await self._ask(
                record,
                f"SELECT {_CODES} FROM {table} WHERE run_id = {{run:UUID}} AND first_lag = 1{within} "  # noqa: S608
                f"ORDER BY {_CODES} LIMIT {{limit:UInt32}}",
                params,
            )
            shown = [tuple(str(row[key]) for key in KEYS) for row in listed[:limit]]
            rows = await self._plan_rows(record, plan, table, within, params, shown[-1]) if shown else []
        starts = tuple(step(plan["first_period"], place, plan["bucket"]) for place in range(plan["periods"]))
        return PlanPage(
            plan["loaded_at"],
            *failure,
            pending,
            starts,
            tuple(
                PlanRow(
                    str(row["series"]),
                    tuple(str(row[key]) for key in KEYS),
                    _floats(row["statistical"]),
                    _floats(row["consensus"]),
                )
                for row in rows
            ),
            encode_cursor(digest, list(shown[-1])) if len(listed) > limit else None,
        )

    async def _plan_rows(
        self,
        record: Record,
        plan: RowMapping,
        table: str,
        within: str,
        params: Mapping[str, Value],
        last: Codes,
    ) -> list[Row]:
        """The numbers of the series up to `last`, as the grid and the export of a plan add them up
        (`horizon.modules.planning.infrastructure.export_reads.read_block`; a test compares the two). A series may have
        several rows in each table. Edits up to the last fold come from that, the later ones from their own rows."""
        params = dict(params) | {
            "version": plan["id"],
            "periods": plan["periods"],
            "folded": plan["folded_seq"],
            "seq": plan["applied_seq"],
            "failed": [seq for seq in plan["failed_seqs"] if seq <= plan["applied_seq"]],
            **{f"last_{key}": code for key, code in zip(KEYS, last, strict=True)},
        }
        within += f" AND item_code <= {{last_item_code:String}} AND ({_CODES}) <= ({_named('last')})"
        later = "seq > {folded:UInt32} AND seq <= {seq:UInt32} AND seq NOT IN {failed:Array(UInt32)}"
        added = [("support_plan_edits", later), ("support_plan_edits_by_code", later)]
        if plan["folded_seq"]:
            folded = "seq = {folded:UInt32}"
            added += [("support_plan_folds", folded), ("support_plan_folds_by_code", folded)]
        edits = "".join(
            f" UNION ALL SELECT series_id, {_CODES}, arrayWithConstant({{periods:UInt32}}, 0.) AS forecasts, "  # noqa: S608
            f"added, 1 AS edited FROM {name} WHERE plan_version_id = {{version:UUID}} AND {which}{within}"
            for name, which in added
        )
        return await self._ask(
            record,
            f"SELECT toString(any(series_id)) AS series, {_CODES}, sumForEach(forecasts) AS statistical, "  # noqa: S608
            f"if(max(edited) = 1, arrayMap((one, more) -> round(one + more, {DECIMALS}), statistical, "
            "sumForEach(added)), statistical) AS consensus FROM ("
            f"SELECT series_id, {_CODES}, forecast AS forecasts, arrayWithConstant({{periods:UInt32}}, 0.) AS added, "
            f"0 AS edited FROM {table} WHERE run_id = {{run:UUID}}{within}{edits}) "
            f"GROUP BY {_CODES} ORDER BY {_CODES}",
            params,
        )

    @asynccontextmanager
    async def _recorded(self, view: View, item: UUID, series: str | None = None) -> AsyncIterator[Record]:
        """The record of a read. When the block ends, PostgreSQL says once more that the access is open: what was read
        of one that ended meanwhile is not shown."""
        if self.clickhouse is None:
            raise SupportNumbersNotConfigured("the console has no address of ClickHouse (HORIZON_SUPPORT_CH_URL)")
        record = await self.reader.record(view, item, series)
        yield record
        async with record.transaction():
            pass

    async def _ask(self, record: Record, sql: str, params: Mapping[str, Value]) -> list[Row]:
        """The rows of one question, with a key of its own. The transaction ends before ClickHouse is asked."""
        assert self.clickhouse is not None  # `_recorded` looked
        async with record.transaction() as connection:
            key_of = text("SELECT login, password, key FROM support.number_key(:what)")
            given = (await connection.execute(key_of, {"what": record.view.value})).one_or_none()
        if given is None:
            raise SupportNumbersNotConfigured("the migration job has not made the login of support access")
        who, setting = Credentials(given.login, given.password), {KEY_SETTING: given.key}
        door = f"support_{record.view.value.removesuffix('_numbers')}_key"
        try:
            tried = f"SELECT 1 AS open FROM {door} LIMIT 1"  # noqa: S608 - a name from the code
            before = await self.clickhouse.query(who, tried, None, setting)
            rows = await self.clickhouse.query(who, sql, params, setting) if before else []
            after = before and await self.clickhouse.query(who, tried, None, setting)
        except ClickHouseError as error:
            if error.code in RETRYABLE:
                raise ServingBusy("the serving store did not answer; try again") from error
            raise
        if not after:
            raise SupportNumbersOpening("the numbers of this access are not open yet")
        return rows


async def _one(record: Record, view: Any, id_: UUID) -> RowMapping | None:
    async with record.transaction() as connection:
        row = (await connection.execute(select(view).where(view.c.id == id_))).one_or_none()
    return None if row is None else row._mapping


def _is_loaded(run: RowMapping) -> bool:
    return run["loaded_at"] is not None and run["pruned_at"] is None and run["bucket"] is not None


def _within(item: str | None, from_item: str | None, after: Codes | None, params: dict[str, Value]) -> str:
    """Which series a page may have. The first code is also compared on its own: a range of the table's order, which the
    codes together are not to ClickHouse."""
    within = ""
    if item is not None:
        params["item"] = item
        within += " AND item_code = {item:String}"
    if from_item is not None:
        params["from_item"] = from_item
        within += " AND item_code >= {from_item:String}"
    if after is not None:
        params |= {f"after_{key}": code for key, code in zip(KEYS, after, strict=True)}
        within += f" AND item_code >= {{after_item_code:String}} AND ({_CODES}) > ({_named('after')})"
    return within


def _named(name: str) -> str:
    return ", ".join(f"{{{name}_{key}:String}}" for key in KEYS)


def step(day: date, periods: int, bucket: str) -> date:
    """The start of the period `periods` after the one that starts on `day`, or before it."""
    if bucket == "month":
        months = day.year * 12 + day.month - 1 + periods
        return date(months // 12, months % 12 + 1, 1)
    return day + timedelta(days=periods * (7 if bucket == "week" else 1))


def _period(row: Row) -> ForecastPeriod:
    pairs = zip(_floats(row["quantile_levels"]), _floats(row["quantiles"]), strict=True)
    return ForecastPeriod(_day(row["period_start"]), float(str(row["forecast"])), tuple(sorted(pairs)))


def _day(value: object) -> date:
    return date.fromisoformat(str(value))


def _floats(value: object) -> tuple[float, ...]:
    if not isinstance(value, Sequence) or isinstance(value, str):
        raise TypeError("expected an array")
    return tuple(float(str(one)) for one in value)
