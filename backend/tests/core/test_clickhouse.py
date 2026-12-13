"""The ClickHouse client and migration files, without a server (issue #18)."""

from __future__ import annotations

import asyncio
import uuid
from datetime import date
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest

from horizon.core.clickhouse import ClickHouse, ClickHouseError, Credentials, TenantIdentities, identifier
from horizon.core.clickhouse_migrations import MIGRATIONS, MigrationError, load_migrations

WHO = Credentials("t_x", "secret")


def recording(status: int = 200, text: str = "") -> tuple[ClickHouse, list[httpx.Request]]:
    sent: list[httpx.Request] = []

    def answer(request: httpx.Request) -> httpx.Response:
        sent.append(request)
        headers = {"X-ClickHouse-Exception-Code": "497"} if status != 200 else {}
        return httpx.Response(status, text=text, headers=headers)

    return ClickHouse("http://ch", "horizon", transport=httpx.MockTransport(answer)), sent


def test_values_travel_as_parameters_never_in_the_sql() -> None:
    clickhouse, sent = recording(text='{"n":"1"}\n')
    run, evil = uuid.uuid4(), "x'); DROP TABLE forecast; --"

    rows = asyncio.run(
        clickhouse.query(
            WHO,
            "SELECT count() AS n FROM forecast WHERE run_id = {run:UUID} AND model = {m:String} "
            "AND source IN {s:Array(String)} AND period_start = {d:Date}",
            {"run": run, "m": evil, "s": ["a", "b'c"], "d": date(2026, 1, 5)},
        )
    )

    query = parse_qs(urlsplit(str(sent[0].url)).query)
    assert rows == [{"n": "1"}]
    assert evil not in sent[0].content.decode()
    assert (query["param_run"], query["param_m"], query["param_s"]) == ([str(run)], [evil], ["['a','b\\'c']"])
    assert query["param_d"] == ["2026-01-05"] and query["database"] == ["horizon"]
    assert (sent[0].headers["X-ClickHouse-User"], sent[0].headers["X-ClickHouse-Key"]) == ("t_x", "secret")


def test_an_insert_sends_its_query_in_the_url_and_the_data_as_the_body() -> None:
    clickhouse, sent = recording()

    asyncio.run(
        clickhouse.insert(WHO, "INSERT INTO t FORMAT Parquet", b"PAR1", settings={"insert_deduplication_token": "k"})
    )

    query = parse_qs(urlsplit(str(sent[0].url)).query)
    assert (query["query"], query["insert_deduplication_token"], sent[0].content) == (
        ["INSERT INTO t FORMAT Parquet"],
        ["k"],
        b"PAR1",
    )


def test_an_error_keeps_its_code_and_name_and_never_the_servers_text() -> None:
    text = "Code: 497. DB::Exception: value 'ACME-123' denied. (ACCESS_DENIED) (version 26.8.61.11 (official build))"
    clickhouse, _ = recording(status=403, text=text)

    with pytest.raises(ClickHouseError) as refused:
        asyncio.run(clickhouse.query(WHO, "SELECT 1"))

    assert (refused.value.code, refused.value.name) == (497, "ACCESS_DENIED")
    assert "ACME" not in str(refused.value)


def test_the_credentials_repr_hides_the_password() -> None:
    assert "secret" not in repr(WHO)


@pytest.mark.parametrize("name", ["", "Horizon", "1db", "a-b", "a;b", "a" * 64])
def test_a_name_used_in_ddl_must_be_plain(name: str) -> None:
    with pytest.raises(ValueError, match="ClickHouse name"):
        identifier(name)


class Signer:
    def __init__(self) -> None:
        self.calls = 0

    async def sign(self, key_ref: str, message: bytes) -> bytes:
        self.calls += 1
        return (key_ref.encode() + message)[-32:].ljust(32, b"\0")


def test_passwords_are_derived_per_user_and_version_and_asked_for_once() -> None:
    signer = Signer()
    identities = TenantIdentities(signer, "k", 1)  # type: ignore[arg-type]
    rotated = TenantIdentities(signer, "k", 2)  # type: ignore[arg-type]
    tenant = uuid.uuid4()

    async def scenario() -> tuple[Credentials, Credentials, Credentials, Credentials]:
        reader = await identities.reader(tenant)
        again = await identities.reader(tenant)
        return reader, again, await identities.batch(tenant), await rotated.reader(tenant)

    reader, again, batch, new = asyncio.run(scenario())
    assert reader == again and signer.calls == 3  # the second read came from the cache
    assert reader.user == f"t_{tenant.hex}" and batch.user == f"t_{tenant.hex}_batch"
    assert len({reader.password, batch.password, new.password}) == 3


def test_the_migrations_are_numbered_once_each_and_name_the_database() -> None:
    found = load_migrations(database="horizon_x")

    assert [m.name for m in found] == sorted(path.name for path in MIGRATIONS.glob("*.sql"))
    assert all("${database}" not in statement for m in found for statement in m.statements)
    assert any(
        "CREATE TABLE IF NOT EXISTS horizon_x.forecast" in statement for m in found for statement in m.statements
    )


@pytest.mark.parametrize("names", [["0001_a.sql", "0001_b.sql"], ["1_a.sql"], ["0001_A.sql"]])
def test_a_misnamed_or_doubled_migration_is_refused(tmp_path: Path, names: list[str]) -> None:
    for name in names:
        (tmp_path / name).write_text("SELECT 1;\n", encoding="utf-8")
    with pytest.raises(MigrationError):
        load_migrations(tmp_path, database="horizon")
