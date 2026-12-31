"""The ClickHouse client and migration files, without a server (issue #18)."""

from __future__ import annotations

import asyncio
import uuid
from datetime import date
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest

from horizon.core.clickhouse import (
    INSERT_TIMEOUT_SECONDS,
    RETRYABLE,
    UNREACHABLE,
    ClickHouse,
    ClickHouseError,
    Credentials,
    TenantIdentities,
    check_runtime,
    identifier,
)
from horizon.core.clickhouse_migrations import MIGRATIONS, MigrationError, load_migrations
from horizon.core.settings import SettingsError, load_settings

WHO = Credentials("t_x", "secret")


def recording(status: int = 200, text: str = "") -> tuple[ClickHouse, list[httpx.Request]]:
    sent: list[httpx.Request] = []

    def answer(request: httpx.Request) -> httpx.Response:
        sent.append(request)
        headers = {"X-ClickHouse-Exception-Code": "497"} if status != 200 else {}
        return httpx.Response(status, text=text, headers=headers)

    return ClickHouse("http://ch", "horizon", transport=httpx.MockTransport(answer)), sent


def test_a_value_with_a_line_separator_stays_in_its_row() -> None:
    clickhouse, _ = recording(text='{"code":"A\u0085B"}\n{"code":"C\u2028D"}\n')

    rows = asyncio.run(clickhouse.query(WHO, "SELECT code FROM t"))

    assert rows == [{"code": "A\u0085B"}, {"code": "C\u2028D"}]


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
    # strings are sent in ClickHouse's escaped format (tested against the server in the integration tests)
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


# The SHA-256 of 0001 as it was first applied: adding the replication placeholders must not change it.
APPLIED_0001 = "cdf1c3a3d390aba3b34bfc908d24247f5981a46d31cfd0a010e22391583245a5"


def test_one_node_makes_single_node_tables_and_keeps_applied_checksums() -> None:
    found = load_migrations(database="horizon_x")

    statements = [statement for m in found for statement in m.statements]
    assert found[0].sha256 == APPLIED_0001
    assert not any("Replicated" in s or "ON CLUSTER" in s or "${" in s for s in statements)


def test_a_cluster_makes_replicated_tables_on_every_node_with_the_same_checksums() -> None:
    one_node = load_migrations(database="horizon_x")
    cluster = load_migrations(database="horizon_x", cluster="horizon")

    tables = [s for m in cluster for s in m.statements if s.startswith("CREATE TABLE")]
    assert [m.sha256 for m in cluster] == [m.sha256 for m in one_node]
    merged = [s for s in tables if "ENGINE = Merge(horizon_x, " in s]  # no rows of their own to replicate
    assert (len(tables), len(merged)) == (20, 3)
    assert all(" ON CLUSTER horizon\n" in s for s in tables)
    assert all("ENGINE = Replicated" in s for s in tables if s not in merged)
    views = [s for m in cluster for s in m.statements if s.startswith("CREATE VIEW")]
    assert all(" ON CLUSTER horizon\n" in s for s in views)
    assert not any("ON CLUSTER" in s for m in cluster for s in m.statements if s not in tables and s not in views)


def test_a_cluster_name_is_an_identifier() -> None:
    with pytest.raises(ValueError, match="ClickHouse name"):
        load_migrations(database="horizon_x", cluster="horizon; DROP")


@pytest.mark.parametrize("names", [["0001_a.sql", "0001_b.sql"], ["1_a.sql"], ["0001_A.sql"]])
def test_a_misnamed_or_doubled_migration_is_refused(tmp_path: Path, names: list[str]) -> None:
    for name in names:
        (tmp_path / name).write_text("SELECT 1;\n", encoding="utf-8")
    with pytest.raises(MigrationError):
        load_migrations(tmp_path, database="horizon")


DEPLOYED = {"HORIZON_ENVIRONMENT": "staging", "HORIZON_KEY_SERVICE": "aws-kms", "HORIZON_CH_KEY": "alias/ch"}


def deployed(monkeypatch: pytest.MonkeyPatch, **extra: str) -> None:
    for name, value in {**DEPLOYED, **extra}.items():
        monkeypatch.setenv(name, value)


def test_clickhouse_settings_are_all_or_nothing_and_over_tls_when_deployed(monkeypatch: pytest.MonkeyPatch) -> None:
    deployed(monkeypatch, HORIZON_CH_URL="http://clickhouse:8123")
    with pytest.raises(SettingsError, match="https"):
        load_settings()
    monkeypatch.setenv("HORIZON_CH_URL", "https://clickhouse:8443")
    monkeypatch.delenv("HORIZON_CH_KEY")
    with pytest.raises(SettingsError, match="partly configured"):
        load_settings()


def test_a_deployed_runtime_never_holds_the_clickhouse_administrator(monkeypatch: pytest.MonkeyPatch) -> None:
    deployed(monkeypatch, HORIZON_CH_URL="https://clickhouse:8443", HORIZON_CH_ADMIN_USER="ddl_admin")
    with pytest.raises(SettingsError, match="administrator"):
        check_runtime(load_settings(), needs_projections=False)


def test_a_deployed_worker_that_publishes_runs_needs_clickhouse(monkeypatch: pytest.MonkeyPatch) -> None:
    deployed(monkeypatch)
    settings = load_settings()

    check_runtime(settings, needs_projections=False)  # an ingestion worker, say
    with pytest.raises(SettingsError, match="projections"):
        check_runtime(settings, needs_projections=True)


def test_the_setting_says_where_new_rows_of_the_grid_go(monkeypatch: pytest.MonkeyPatch) -> None:
    deployed(monkeypatch, HORIZON_CH_URL="https://clickhouse:8443")
    for value, table in ((None, "plan_edits_by_code"), ("true", "plan_edits_by_code"), ("false", "plan_edits")):
        if value is not None:
            monkeypatch.setenv("HORIZON_SERIES_BY_CODE", value)
        clickhouse = ClickHouse.from_settings(load_settings())
        assert clickhouse is not None and clickhouse.target("plan_edits") == table


def test_no_answer_is_a_retryable_error_and_an_insert_may_run_long() -> None:
    seen: list[httpx.Request] = []

    def lost(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        raise httpx.ReadTimeout("no answer", request=request)

    clickhouse = ClickHouse("http://ch", "horizon", transport=httpx.MockTransport(lost))
    with pytest.raises(ClickHouseError) as unanswered:
        asyncio.run(clickhouse.insert(WHO, "INSERT INTO t FORMAT Parquet", b"PAR1"))

    assert unanswered.value.code == UNREACHABLE and UNREACHABLE in RETRYABLE
    assert "secret" not in str(unanswered.value)
    assert seen[0].extensions["timeout"]["read"] == INSERT_TIMEOUT_SECONDS


def test_long_parameters_travel_in_the_body() -> None:
    """The address of a request has room for 65,536 characters."""
    clickhouse, sent = recording(text='{"n":1}')
    sql = "SELECT count() AS n FROM t WHERE code IN {codes:Array(String)}"
    codes = [f"é{place:05d}" for place in range(7_000)]
    for some in (codes[:10], codes):
        assert asyncio.run(clickhouse.query(WHO, sql, {"codes": some, "run": 7})) == [{"n": 1}]
    short, long = sent
    assert short.content.decode().startswith(sql) and "param_codes" in parse_qs(urlsplit(str(short.url)).query)
    assert parse_qs(urlsplit(str(long.url)).query) == {"database": ["horizon"]}
    assert long.headers["content-type"].startswith("multipart/form-data")
    body = long.content.decode()
    assert f'name="query"\r\n\r\n{sql}\nFORMAT JSONEachRow\r\n' in body
    assert 'name="param_run"\r\n\r\n7\r\n' in body and f"'{codes[-1]}']\r\n" in body
