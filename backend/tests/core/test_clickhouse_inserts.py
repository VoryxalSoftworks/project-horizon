"""The wait for inserts before a deploy's migrations, without a server (#510)."""

from __future__ import annotations

import asyncio
import json
from collections.abc import Callable, Sequence

import httpx
import pytest

from horizon.core import clickhouse_inserts
from horizon.core.clickhouse import ClickHouse, ClickHouseError, Credentials
from horizon.core.clickhouse_inserts import PROJECTION_TABLES, InsertsStillRunning, wait_for_inserts
from horizon.core.retention import CLICKHOUSE, EnforcedBy
from horizon.entrypoints import clickhouse_migrate

ADMIN = Credentials("admin", "synthetic")
Answer = dict[str, float] | int  # the inserts that run and for how long, or an HTTP status


@pytest.fixture(autouse=True)
def _no_pause(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(clickhouse_inserts, "POLL_SECONDS", 0)


def answering(answers: Sequence[Answer]) -> tuple[ClickHouse, list[httpx.Request]]:
    """A server that gives these answers in turn, and the last one from then on."""
    sent: list[httpx.Request] = []

    def answer(request: httpx.Request) -> httpx.Response:
        found = answers[min(len(sent), len(answers) - 1)]
        sent.append(request)
        if isinstance(found, int):
            return httpx.Response(found, text="secret text of a query")
        return httpx.Response(
            200, text="\n".join(json.dumps({"query_id": name, "elapsed": age}) for name, age in found.items())
        )

    return ClickHouse("http://ch", "horizon", transport=httpx.MockTransport(answer)), sent


def test_it_waits_for_what_runs_at_the_start_and_not_for_what_begins_later() -> None:
    clickhouse, sent = answering([{"old": 5.0, "older": 9.0}, {"old": 6.0, "new": 0.1}, {"new": 1.1}])

    assert asyncio.run(wait_for_inserts(clickhouse, ADMIN)) == 2
    assert len(sent) == 3


def test_with_nothing_running_it_asks_once() -> None:
    clickhouse, sent = answering([{}])

    assert asyncio.run(wait_for_inserts(clickhouse, ADMIN)) == 0
    assert len(sent) == 1
    assert "database" not in sent[0].url.params  # a first install has no database yet


def test_at_the_limit_it_says_how_many_are_left_and_for_how_long() -> None:
    clickhouse, _ = answering([{"a": 100.0, "b": 341.6}])

    with pytest.raises(InsertsStillRunning, match=r"^2 insert\(s\) .* after 0 s, the longest for 342 s$"):
        asyncio.run(wait_for_inserts(clickhouse, ADMIN, seconds=0))


@pytest.mark.parametrize("answers", [[500], [{"a": 1.0}, 500]], ids=["at the start", "while it waits"])
def test_a_server_that_does_not_answer_is_an_error(answers: list[Answer]) -> None:
    clickhouse, _ = answering(answers)

    with pytest.raises(ClickHouseError) as raised:
        asyncio.run(wait_for_inserts(clickhouse, ADMIN))
    assert "secret" not in str(raised.value)


def test_it_asks_every_replica_of_a_cluster_and_never_ends_a_query() -> None:
    clickhouse, sent = answering([{}])
    asyncio.run(wait_for_inserts(clickhouse, ADMIN, cluster="main"))
    asyncio.run(wait_for_inserts(clickhouse, ADMIN))

    clustered, single = (request.content.decode() for request in sent)
    assert "FROM clusterAllReplicas(main, system.processes)" in clustered
    assert "skip_unavailable_shards = 0" in clustered  # a replica that is down is not one without inserts
    assert "FROM system.processes" in single
    assert "KILL" not in clustered + single


@pytest.mark.whole
def test_it_knows_every_table_that_holds_rows() -> None:
    """All are written by the projection queue alone. A table of another queue leaves this list, with its reason."""
    assert set(PROJECTION_TABLES) == {table for table, kept in CLICKHOUSE.items() if kept.by is not EnforcedBy.VIEW} - {
        "schema_migrations",
        "support_keys",  # the billing queue's: one short insert for each support access
    }


@pytest.fixture
def run(monkeypatch: pytest.MonkeyPatch) -> Callable[[Sequence[Answer]], int]:
    def main(answers: Sequence[Answer]) -> int:
        async def migrate(*_: object, **__: object) -> list[str]:
            raise AssertionError("the wait migrates nothing")

        monkeypatch.setattr(ClickHouse, "from_settings", lambda _settings: answering(answers)[0])
        monkeypatch.setattr(clickhouse_migrate, "migrate", migrate)
        return clickhouse_migrate.main(["--wait-for-inserts"])

    return main


def test_the_command_fails_so_that_no_migration_follows(
    run: Callable[[Sequence[Answer]], int], monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    assert run([{}]) == 0
    assert run([{"a": 1.0}, {}]) == 0
    assert run([500]) == 1

    async def at_the_limit(*_: object, **__: object) -> int:
        raise InsertsStillRunning("1 insert(s) left")

    monkeypatch.setattr(clickhouse_migrate, "wait_for_inserts", at_the_limit)
    assert run([{}]) == 1
    error = capsys.readouterr().err
    assert "1 insert(s) left" in error and "secret" not in error


def test_a_deployed_job_without_clickhouse_does_not_go_on(deployed: None, capsys: pytest.CaptureFixture[str]) -> None:
    assert clickhouse_migrate.main(["--wait-for-inserts"]) == 2
    assert "HORIZON_CH_URL" in capsys.readouterr().err
