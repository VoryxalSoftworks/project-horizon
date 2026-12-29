"""How fast the planning grid answers (issue #414, 02-data-platform §4.3): p95 of `grid:query` on a tenant of 200,000
series, one request at a time. And how long the ranges of the same rows take (`grid:ranges`, #418), which are asked for
after the numbers and have no target.

The same queries also go to a second plan on the same run that has many edits (#31), as slow as the worker leaves one to
read: edits of the whole plan that are folded, and after the fold as many rows of small edits as do not fold yet.

And metric queries of that second plan (`metrics:query`, #563), which add up every series by other dimensions. A person
does not wait for them as for the grid: they have the 10 seconds that ClickHouse gives a tenant's reader. With
`--millions`, only these are timed, on as many million series: the largest tenant has 2.

It runs on the local stack (`make up`), in databases of its own that it drops at the end. The rows are made by the
databases from numbers, in the tables' own shape, so it measures reading and not loading. The requests go through the
whole API in this process: identity, rate limits, validation, PostgreSQL, ClickHouse and the answer's JSON.

A time means little without the machine and what else it was doing, so the report has both."""

from __future__ import annotations

import asyncio
import importlib
import io
import logging
import os
import platform
import random
import statistics
import sys
import time
import uuid
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import asyncpg  # type: ignore[import-untyped]
import httpx
from alembic import command
from alembic.config import Config

from horizon.core.clickhouse import (
    ClickHouse,
    TenantIdentities,
    admin_credentials,
    batch_name,
    provision_tenant,
    reader_name,
)
from horizon.core.clickhouse_migrations import migrate
from horizon.core.db_roles import ADMIN, bootstrap_database, local_password, local_passwords
from horizon.core.settings import load_settings
from horizon.entrypoints.api import create_app

ITEMS, LOCATIONS, CHANNELS, CUSTOMERS = 4_000, 25, 2, 500
SERIES = ITEMS * LOCATIONS * CHANNELS
MILLION = 1_000_000 // SERIES  # times the locations
PERIODS = 52
EDITED = 300  # series, by each of the small edits
EDITS = SERIES // 2 // EDITED  # of them: as many as the worker leaves unfolded (planning, `needs_fold`)
FOLDED = 5  # edits of the whole plan, in the fold
ERRORS = 52  # per series: four test origins of 13 weeks
# Members under one node of each level above them, level 2 first.
FANOUT = {
    "product": (6, 18, 36, 108, 216, 432, 864),
    "location": (2, 6, 12),
    "customer": (10, 100),
    "channel": (2,),
}
PREFIX = {"product": "P", "location": "L", "customer": "C", "channel": "H"}
MEMBERS = {"product": ITEMS, "location": LOCATIONS, "customer": CUSTOMERS, "channel": CHANNELS}
TARGET_MS = 300.0
METRICS_TARGET_MS = 10_000.0
METRICS_EVERY = 10  # turns of the others
BUSY_PERCENT = 20.0  # of the machine, by everything else: above it the times are not those of an idle machine

type Body = dict[str, Any]


@dataclass(frozen=True, slots=True)
class Timed:
    name: str
    milliseconds: list[float]

    def quantile(self, share: float) -> float:
        ordered = sorted(self.milliseconds)
        return ordered[min(len(ordered) - 1, int(share * len(ordered)))]


@dataclass(frozen=True, slots=True)
class Size:
    """The tenant above, or one with `times` its locations, each with as many series."""

    times: int = 1

    @property
    def series(self) -> int:
        return SERIES * self.times

    @property
    def edits(self) -> int:
        return EDITS * self.times

    @property
    def folded(self) -> int:
        """An edit that is folded is not read again, so of a large plan there is one."""
        return FOLDED if self.times == 1 else 1

    def members(self, hierarchy: str) -> int:
        return MEMBERS[hierarchy] * (self.times if hierarchy == "location" else 1)

    def slices(self, rows: int) -> list[str]:
        """The numbers of the rows, in as many inserts as keep each within a batch user's memory."""
        return [f"numbers({first}, {min(SERIES, rows - first)})" for first in range(0, rows, SERIES)]


def _node(hierarchy: str, level: int, place: int) -> str:
    return f"{PREFIX[hierarchy]}{level}-{place:05d}"


def _filter(hierarchy: str, level: int, choose: random.Random) -> Body:
    last = (MEMBERS[hierarchy] - 1) // FANOUT[hierarchy][level - 2]
    return {"hierarchy": hierarchy, "level": level, "codes": [_node(hierarchy, level, choose.randint(0, last))]}


def queries(choose: random.Random) -> Mapping[str, Callable[[], Body]]:
    """What planners ask, from the whole company down to one corner of it; the nodes change from one to the next."""

    def rows(*levels: tuple[str, int]) -> list[Body]:
        return [{"hierarchy": hierarchy, "level": level} for hierarchy, level in levels]

    return {
        "top level, every series": lambda: {"rows": rows(("product", 8))},
        "product line, 200 rows": lambda: {"rows": rows(("product", 2)), "limit": 200},
        "SKU, 200 rows": lambda: {"rows": rows(("product", 1)), "limit": 200},
        "state, inside a category": lambda: {
            "rows": rows(("product", 5), ("location", 3)),
            "parents": _filter("product", 5, choose)["codes"],
        },
        "SKU, filtered in 4 hierarchies": lambda: {
            "rows": rows(("product", 1)),
            "limit": 200,
            "filters": [
                _filter("product", 7, choose),
                _filter("location", 4, choose),
                _filter("customer", 3, choose),
                _filter("channel", 2, choose),
            ],
        },
    }


def questions() -> Mapping[str, Body]:
    """Metric queries of the whole plan, by more and more of its dimensions."""
    of_orders = {"filters": [{"dimension": "demand_type", "codes": ["order"]}], "limit": 1000}
    shapes: Mapping[str, Body] = {
        "the whole plan": {},
        "by month": {"dimensions": ["period"], "bucket": "month"},
        "state by month": {"dimensions": ["location_level_3", "period"], "bucket": "month"},
        "the 1,000 largest SKUs": {"dimensions": ["item"], "order_by": "plan_quantity"},
        "nodes of 4 hierarchies": {
            "dimensions": ["product_level_5", "location_level_2", "customer_level_3", "channel_level_2"]
        },
    }
    both = {"version": 1, "metrics": ["plan_quantity", "plan_forecast_quantity"]}
    return {name: {**both, **of_orders, **shape} for name, shape in shapes.items()}


def busy(seconds: float = 1.0) -> float | None:
    """How much of the machine is in use while the benchmark asks nothing, in percent; None when it cannot be told."""
    try:
        psutil = importlib.import_module("psutil")
    except ImportError:
        return None
    return float(psutil.cpu_percent(interval=seconds))


def run(
    repeats: int, backend: Path, size: Size
) -> tuple[list[Timed], list[Timed], list[Timed], list[float | None], str]:
    """`repeats` requests of each kind, taken in turns, after one of each that is not counted, for the numbers, of the
    plan without edits and of the one with many, and for the ranges; and fewer metric queries. Also how busy the
    machine was before, between and after them, and what it is."""
    logging.getLogger("opentelemetry").setLevel(logging.CRITICAL)  # the collector need not run
    name = f"horizon_grid_{uuid.uuid4().hex[:8]}"
    tenant, version, edited = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    changed = {
        "HORIZON_ENVIRONMENT": "local",
        "HORIZON_PG_DATABASE": name,
        "HORIZON_CH_DATABASE": name,
        "HORIZON_DEV_TENANT": str(tenant),
        "HORIZON_DEV_ROLES": "viewer",
        "HORIZON_RATE_LIMIT_USER_PER_MINUTE": "1000000",
        "HORIZON_RATE_LIMIT_TENANT_PER_MINUTE": "1000000",
    }
    before = {key: os.environ.get(key) for key in changed}
    os.environ.update(changed)
    try:
        asyncio.run(_as_admin("horizon", f'CREATE DATABASE "{name}"'))
        asyncio.run(bootstrap_database(load_settings(local_database_role=ADMIN), local_passwords()))
        config = Config(toml_file=str(backend / "pyproject.toml"), stdout=io.StringIO())
        config.attributes["configure_logging"] = False
        command.upgrade(config, "head")
        asyncio.run(_prepare(name, tenant, version, edited, size))
        load = [busy()]
        timed, ranges, metrics = asyncio.run(_time(version, edited, repeats, load, size))
        return timed, ranges, metrics, [*load, busy()], asyncio.run(_machine())
    finally:
        asyncio.run(_drop(name, tenant))
        for key, value in before.items():
            os.environ.pop(key, None)
            if value is not None:
                os.environ[key] = value


async def _as_admin(database: str, *statements: str) -> None:
    settings = load_settings(local_database_role=ADMIN)
    connection = await asyncpg.connect(
        host=settings.pg_host, port=settings.pg_port, user=ADMIN, password=local_password(ADMIN), database=database
    )
    try:
        for statement in statements:
            await connection.execute(statement)
    finally:
        await connection.close()


async def _with_clickhouse(work: Callable[[ClickHouse], Awaitable[None]]) -> None:
    clickhouse = ClickHouse.from_settings(load_settings(local_database_role=ADMIN))
    if clickhouse is None:
        raise ValueError("the grid benchmark needs the local stack's ClickHouse")
    try:
        await work(clickhouse)
    finally:
        await clickhouse.aclose()


async def _prepare(name: str, tenant: uuid.UUID, version: uuid.UUID, edited: uuid.UUID, size: Size) -> None:
    """The two plan versions, their trees and what the grid reads, as the loads and the edits leave them. The
    benchmark's own database, so the keys to tables it does not read (snapshots) are not checked."""
    run_id = uuid.uuid4()
    trees = {hierarchy: uuid.uuid4() for hierarchy in FANOUT}
    statements = [
        "SET session_replication_role = replica",
        "INSERT INTO forecasting.runs (tenant_id, id, scope, snapshot_id, as_of, horizon, configuration, "  # noqa: S608
        "configuration_sha256, code_version, status, output_manifest_sha256, finished_at) "
        f"VALUES ('{tenant}', '{run_id}', 'default', gen_random_uuid(), '2026-01-01', {PERIODS}, '{{}}', "
        f"'{'0' * 64}', 'benchmark', 'completed', '{'0' * 64}', now())",
        "INSERT INTO planning.plan_versions (tenant_id, id, scope, version, name, run_id, created_by) "  # noqa: S608
        f"VALUES ('{tenant}', '{version}', 'default', 1, 'Benchmark', '{run_id}', 'benchmark'), "
        f"('{tenant}', '{edited}', 'default', 2, 'With edits', '{run_id}', 'benchmark')",
        "INSERT INTO planning.adjustments (tenant_id, id, plan_version_id, seq, base_seq, operation, value, scope, "  # noqa: S608
        "first_period, last_period, reason, created_by, status, series, delta, ended_at) "
        f"SELECT '{tenant}', gen_random_uuid(), '{edited}', n, n - 1, 'scale', 1.01, '[]', '2026-01-05', '2026-12-28', "
        f"'Benchmark', 'benchmark', 'applied', CASE WHEN n > {size.folded} THEN {EDITED} ELSE {size.series} END, 0, "
        "now() "
        f"FROM generate_series(1, {size.folded + size.edits}) n",
        "INSERT INTO planning.adjustment_folds (tenant_id, plan_version_id, seq, series) "  # noqa: S608
        f"VALUES ('{tenant}', '{edited}', {size.folded}, {size.series})",
        "INSERT INTO planning.grid_loads "  # noqa: S608
        "(tenant_id, kind, target_id, rows, first_period, periods, bucket, demand_types, by_code) "
        f"VALUES ('{tenant}', 'run', '{run_id}', {size.series}, '2026-01-05', {PERIODS}, 'week', "
        "'{order,shipment}', true)",
        "INSERT INTO catalog.items (tenant_id, id, item_code, description, uom, lifecycle_status) "  # noqa: S608
        f"SELECT '{tenant}', gen_random_uuid(), 'P1-' || lpad(n::text, 5, '0'), 'Item ' || n, 'UN', 'active' "
        f"FROM generate_series(0, {ITEMS - 1}) n",
    ]
    for hierarchy, tree in trees.items():
        levels = [(1, 1), *enumerate(FANOUT[hierarchy], start=2)]
        statements += [
            "INSERT INTO planning.plan_version_hierarchies "  # noqa: S608
            f"VALUES ('{tenant}', '{version}', '{hierarchy}', 1, '{tree}'), "
            f"('{tenant}', '{edited}', '{hierarchy}', 1, '{tree}')",
            f"INSERT INTO planning.grid_loads (tenant_id, kind, target_id, rows) "  # noqa: S608
            f"VALUES ('{tenant}', 'hierarchy', '{tree}', {size.members(hierarchy)})",
        ]
        for level, under in levels:
            statements.append(
                "INSERT INTO catalog.hierarchy_levels (tenant_id, version_id, level, name) "  # noqa: S608
                f"VALUES ('{tenant}', '{tree}', {level}, 'Level {level}')"
            )
            if level > 1:
                statements.append(
                    "INSERT INTO catalog.hierarchy_nodes (tenant_id, id, version_id, level, node_code, name) "  # noqa: S608
                    f"SELECT '{tenant}', gen_random_uuid(), '{tree}', {level}, "
                    f"'{PREFIX[hierarchy]}{level}-' || lpad(n::text, 5, '0'), 'Node ' || n "
                    f"FROM generate_series(0, {(size.members(hierarchy) - 1) // under}) n"
                )
    await _as_admin(name, *statements, "ANALYZE")

    async def fill(clickhouse: ClickHouse) -> None:
        settings = load_settings(local_database_role=ADMIN)
        admin, identities = admin_credentials(settings), TenantIdentities.from_settings(settings)
        if admin is None or identities is None:
            raise ValueError("the grid benchmark needs the local stack's ClickHouse identities")
        await migrate(clickhouse, admin)
        await provision_tenant(clickhouse, admin, identities, tenant)
        batch = await identities.batch(tenant)

        def code(hierarchy: str, place: str) -> str:
            return f"concat('{PREFIX[hierarchy]}1-', leftPad(toString({place}), 5, '0'))"

        own, locations = "toUUID(getSetting('SQL_tenant_id'))", size.members("location")
        series = (
            "cityHash64(number), "
            f"{code('product', f'number % {ITEMS}')}, {code('location', f'intDiv(number, {ITEMS}) % {locations}')}, "
            f"{code('customer', f'cityHash64(number, 7) % {CUSTOMERS}')}, "
            f"{code('channel', f'intDiv(number, {ITEMS * locations})')}, "
            "if(cityHash64(number, 9) % 10 = 0, 'shipment', 'order')"  # a query reads both and answers one
        )
        keys = f"{own}, {{run:UUID}}, toDate('2026-01-01'), 'benchmark', {series}"
        added = f"arrayMap(lag -> (cityHash64(number, lag, seq) % 10000) / 10000, range({PERIODS}))"
        for rows in (
            f"forecast_series_by_code SELECT {keys}, 1, toDate('2026-01-05'), {PERIODS}, "
            f"arrayMap(lag -> 50 + (cityHash64(number, lag) % 10000) / 100, range({PERIODS}))",
            f"forecast_errors_by_code SELECT {keys}, "
            f"arrayMap(one -> toFloat32((cityHash64(number, one, 3) % 10000) / 100 - 50), range({ERRORS}))",
        ):
            if size.times > 1 and rows.startswith("forecast_errors"):
                continue  # for the ranges alone
            for numbers in size.slices(size.series):
                await clickhouse.execute(batch, f"INSERT INTO {rows} FROM {numbers}", {"run": run_id})
        # Each small edit is of consecutive series: of that many items, in one place.
        whole, small = size.series, size.edits * EDITED
        for table, seq, count in (
            *(("plan_edits_by_code", f"{seq}", whole) for seq in range(1, size.folded + 1)),
            ("plan_folds_by_code", f"{size.folded}", whole),
            ("plan_edits_by_code", f"{size.folded + 1} + intDiv(number, {EDITED})", small),
        ):
            for numbers in size.slices(count):
                await clickhouse.execute(
                    batch,
                    f"INSERT INTO {table} SELECT {own}, {{version:UUID}}, toUInt32({seq}) AS seq, {series}, {added} "  # noqa: S608
                    f"FROM {numbers}",
                    {"version": edited},
                )
        for hierarchy, tree in trees.items():
            nodes = ", ".join(
                f"concat('{PREFIX[hierarchy]}{level}-', leftPad(toString(intDiv(number, {under})), 5, '0'))"
                for level, under in enumerate(FANOUT[hierarchy], start=2)
            )
            await clickhouse.execute(
                batch,
                "INSERT INTO hierarchy_members SELECT toUUID(getSetting('SQL_tenant_id')), {tree:UUID}, "  # noqa: S608
                f"{code(hierarchy, 'number')}, [{nodes}] FROM numbers({size.members(hierarchy)})",
                {"tree": tree},
            )

    await _with_clickhouse(fill)


async def _time(
    version: uuid.UUID, edited: uuid.UUID, repeats: int, load: list[float | None], size: Size
) -> tuple[list[Timed], list[Timed], list[Timed]]:
    app = create_app(load_settings().model_copy(update={"otlp_endpoint": None}))
    asked = queries(random.Random(42))  # noqa: S311 - which nodes to ask for
    timed = {
        (plan, route): {name: Timed(name + more, []) for name in asked}
        for plan, route, more in ((version, "query", ""), (edited, "query", ", edited"), (version, "ranges", ""))
    }
    metrics = {name: Timed(name, []) for name in questions()}
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://benchmark") as http,
    ):
        for turn in range(repeats + 1):
            if turn % 20 == 0:  # by everything else, all along
                load.append(busy(0.5))
            for name, ask in asked.items() if size.times == 1 else ():
                request = {"demand_type": "order", **ask()}
                for (plan, route), times in timed.items():
                    started = time.perf_counter()
                    answer = await http.post(f"/v1/plan-versions/{plan}/grid:{route}", json=request)
                    milliseconds = (time.perf_counter() - started) * 1000
                    if answer.status_code != 200 or not answer.json()["rows"]:
                        raise ValueError(f"{route}, {name}: the API answered {answer.status_code}: {answer.text[:300]}")
                    if plan == edited and route == "query" and answer.json()["seq"] != FOLDED + EDITS:
                        raise ValueError("the edited plan does not have its edits")
                    if turn:
                        times[name].milliseconds.append(milliseconds)
            if size.times == 1 and turn % METRICS_EVERY:
                continue
            for name, body in questions().items():
                started = time.perf_counter()
                answer = await http.post("/v1/metrics:query", json={**body, "plan_version_id": str(edited)})
                milliseconds = (time.perf_counter() - started) * 1000
                if answer.status_code != 200 or not answer.json()["rows"]:
                    raise ValueError(f"metrics, {name}: the API answered {answer.status_code}: {answer.text[:300]}")
                if turn:
                    metrics[name].milliseconds.append(milliseconds)
    if size.times > 1:
        return [], [], list(metrics.values())
    numbers = [*timed[version, "query"].values(), *timed[edited, "query"].values()]
    return numbers, list(timed[version, "ranges"].values()), [one for one in metrics.values() if one.milliseconds]


async def _drop(name: str, tenant: uuid.UUID) -> None:
    async def drop(clickhouse: ClickHouse) -> None:
        admin = admin_credentials(load_settings(local_database_role=ADMIN))
        if admin is None:
            return
        users = ", ".join((reader_name(tenant), batch_name(tenant)))
        roles = ", ".join(f"{name}_{role}" for role in ("reader", "batch", "retention"))
        profiles = ", ".join(f"{name}_{profile}" for profile in ("interactive", "batch", "retention"))
        for statement in (
            f"DROP USER IF EXISTS {users}",
            f"DROP ROLE IF EXISTS {roles}",
            f"DROP SETTINGS PROFILE IF EXISTS {profiles}",
            f"DROP DATABASE IF EXISTS {name}",
        ):
            await clickhouse.execute(admin, statement, in_database=False)

    try:
        await _with_clickhouse(drop)
    finally:
        await _as_admin("horizon", f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')


async def _machine() -> str:
    """The processor, the memory, and ClickHouse with the memory it may use."""
    processor = platform.processor() or platform.machine()
    if sys.platform == "win32":
        import winreg  # noqa: PLC0415 - Windows only

        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, r"HARDWARE\DESCRIPTION\System\CentralProcessor\0") as key:
            processor = str(winreg.QueryValueEx(key, "ProcessorNameString")[0]).strip()
    elif Path("/proc/cpuinfo").exists():
        names = [line for line in Path("/proc/cpuinfo").read_text().splitlines() if line.startswith("model name")]
        processor = names[0].partition(":")[2].strip() if names else processor
    try:
        memory = f"{importlib.import_module('psutil').virtual_memory().total / 2**30:.0f} GiB"
    except ImportError:
        memory = "memory unknown"
    found: list[str] = []

    async def ask(clickhouse: ClickHouse) -> None:
        admin = admin_credentials(load_settings(local_database_role=ADMIN))
        if admin is not None:
            sql = "SELECT version() AS v, value AS m FROM system.server_settings WHERE name = 'max_server_memory_usage'"
            (row,) = await clickhouse.query(admin, sql)
            found.append(f"ClickHouse {row['v']} with {int(str(row['m'])) / 2**30:.1f} GiB")

    await _with_clickhouse(ask)
    return ", ".join([processor, f"{os.cpu_count()} threads", memory, platform.platform(), *found])


def report(
    timed: list[Timed],
    ranges: list[Timed],
    metrics: list[Timed],
    load: list[float | None],
    machine: str,
    size: Size,
) -> tuple[str, bool]:
    """The report, and whether every kind of query was within the target."""
    lines = [
        f"{size.series:,} series x {PERIODS} weeks, one request at a time; edited: {size.folded} edits of every "
        f"series, folded, and {size.edits:,} of {EDITED} since",
        machine,
    ]
    if timed:
        lines.append(f"grid:query (target {TARGET_MS:.0f} ms)")
    for one in timed:
        p50, p95 = statistics.median(one.milliseconds), one.quantile(0.95)
        flag = "" if p95 < TARGET_MS else f"  <- over {TARGET_MS:.0f} ms"
        lines.append(
            f"  {one.name:<40} p50 {p50:6.0f}  p95 {p95:6.0f}  max {max(one.milliseconds):6.0f} ms "
            f"({len(one.milliseconds)}){flag}"
        )
    if timed:
        whole = Timed("every query", [value for one in timed for value in one.milliseconds])
        lines.append(f"  {whole.name:<40} p50 {whole.quantile(0.5):6.0f}  p95 {whole.quantile(0.95):6.0f} ms")
        lines.append("grid:ranges, the ranges of the same rows, asked for after them (no target)")
    for one in ranges:
        p50, p95 = statistics.median(one.milliseconds), one.quantile(0.95)
        lines.append(f"  {one.name:<40} p50 {p50:6.0f}  p95 {p95:6.0f}  max {max(one.milliseconds):6.0f} ms")
    lines.append(f"metrics:query of the edited plan (target {METRICS_TARGET_MS / 1000:.0f} s)")
    for one in metrics:
        flag = "" if max(one.milliseconds) < METRICS_TARGET_MS else "  <- over"
        p50 = statistics.median(one.milliseconds)
        lines.append(f"  {one.name:<40} p50 {p50:6.0f}  max {max(one.milliseconds):6.0f} ms{flag}")
    known = [value for value in load if value is not None]
    use = f"{statistics.median(known):.0f} % (median), {max(known):.0f} % at most" if known else "unknown"
    lines.append(f"machine in use by everything else: {use}")
    if not known or max(known) > BUSY_PERCENT:
        lines.append("warning: the machine was busy, or it cannot be told: these are not the times without load")
    within = all(one.quantile(0.95) < TARGET_MS for one in timed)
    return "\n".join(lines), within and all(max(one.milliseconds) < METRICS_TARGET_MS for one in metrics)
