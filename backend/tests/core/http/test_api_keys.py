"""API keys as the request middleware checks them (issue #399, ADR-0024). The records are a stand-in here;
`tests/migrations/test_api_key_routes.py` reads them from PostgreSQL."""

from __future__ import annotations

import asyncio
import uuid
from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest

from horizon.core.http import api_keys
from horizon.core.http.api_keys import LOOKUPS, REMEMBER, ApiKey, ApiKeyVerifier, KeyCaller, KeyRecord, bearer_key
from horizon.core.http.errors import Unauthenticated
from horizon.core.permissions import Permission
from horizon.core.tenancy import TenantContext

NOW = datetime(2026, 12, 23, tzinfo=UTC)
READ = frozenset({Permission.DATA_READ})


class Records:
    """The stored keys by tenant and id, as RLS shows them, a clock, and how often they were read."""

    def __init__(self) -> None:
        self.rows: dict[tuple[uuid.UUID, uuid.UUID], KeyRecord] = {}
        self.now = NOW.timestamp()
        self.uptime = 0.0
        self.reads = 0
        self.verifier = ApiKeyVerifier(self.find, clock=lambda: self.now, monotonic=lambda: self.uptime)

    def wait(self, seconds: float) -> None:
        self.now += seconds
        self.uptime += seconds

    async def find(self, context: TenantContext, key_id: uuid.UUID) -> KeyRecord | None:
        self.reads += 1
        return self.rows.get((context.tenant_id, key_id))

    def make(self, *, days: float = 1) -> ApiKey:
        key = ApiKey.new(uuid.uuid4(), uuid.uuid4())
        self.rows[key.tenant_id, key.id] = KeyRecord(key.secret_sha256, READ, NOW + timedelta(days=days), revoked=False)
        return key

    def revoke(self, key: ApiKey) -> None:
        self.rows[key.tenant_id, key.id] = replace(self.rows[key.tenant_id, key.id], revoked=True)

    def accepts(self, text: str) -> bool:
        try:
            asyncio.run(self.verifier.verify(text))
        except Unauthenticated as refused:
            assert (str(refused), refused.challenge) == (
                "a valid access token is required",
                'Bearer error="invalid_token"',
            )
            return False
        return True


@pytest.fixture
def records() -> Records:
    return Records()


def test_a_key_names_its_tenant_and_what_it_may_do(records: Records) -> None:
    key = records.make()
    caller = asyncio.run(records.verifier.verify(str(key)))

    assert (caller.tenant.tenant_id, caller.key_id, caller.permissions) == (key.tenant_id, key.id, READ)


def test_every_refusal_is_the_same(records: Records) -> None:
    key, other = records.make(), records.make()
    refused = {
        "another secret": replace(key, secret=other.secret),
        "another tenant": replace(key, tenant_id=other.tenant_id),
        "another key": replace(key, id=other.id),
        "an unknown key": ApiKey.new(uuid.uuid4(), uuid.uuid4()),
        "an expired key": records.make(days=0),
    }
    assert [why for why, one in refused.items() if records.accepts(str(one))] == []
    malformed = ("hzk_", str(key)[:-1], f"{key}a", str(key).upper(), f"{key}\n", str(key).replace("_", "-"))
    assert [text for text in malformed if records.accepts(text)] == []
    assert records.accepts(str(key))


def test_a_revoked_key_stops_within_the_time_it_is_remembered(records: Records) -> None:
    key = records.make()
    assert records.accepts(str(key))
    records.revoke(key)

    records.wait(REMEMBER - 1)
    assert records.accepts(str(key))
    assert records.reads == 1
    records.wait(1)
    records.now -= 3_600  # a wall clock set back gives it no more time
    assert not records.accepts(str(key))
    assert REMEMBER <= 30


def test_a_remembered_key_does_not_outlive_its_expiry(records: Records) -> None:
    key = records.make(days=10 / 86_400)
    assert records.accepts(str(key))

    records.wait(10)
    assert not records.accepts(str(key))


def test_a_remembered_key_vouches_for_no_other_text(records: Records) -> None:
    key = records.make()
    assert records.accepts(str(key))

    assert not records.accepts(str(replace(key, secret="a" * 52)))


def test_a_flood_of_made_up_keys_takes_few_connections() -> None:
    running, most = 0, 0

    async def find(_context: TenantContext, _key_id: uuid.UUID) -> KeyRecord | None:
        nonlocal running, most
        running += 1
        most = max(most, running)
        await asyncio.sleep(0)
        running -= 1
        return None

    async def flood() -> list[object]:
        verifier = ApiKeyVerifier(find)
        keys = [str(ApiKey.new(uuid.uuid4(), uuid.uuid4())) for _ in range(50)]
        return list(await asyncio.gather(*map(verifier.verify, keys), return_exceptions=True))

    assert all(isinstance(answer, Unauthenticated) for answer in asyncio.run(flood()))
    assert most == LOOKUPS


def test_a_key_never_prints_its_secret() -> None:
    key = ApiKey.new(uuid.uuid4(), uuid.uuid4())

    assert key.secret not in repr(key)
    assert ApiKey.parse(str(key)) == key
    assert len(key.secret) == 52  # 256 bits in base32


@pytest.mark.parametrize(
    ("header", "found"),
    [
        ("Bearer hzk_x", "hzk_x"),
        ("bearer  hzk_x ", "hzk_x"),
        ("Bearer eyJ.hzk_.x", None),
        ("Basic hzk_x", None),
        ("hzk_x", None),
        ("", None),
        (None, None),
    ],
)
def test_the_prefix_tells_a_key_from_an_access_token(header: str | None, found: str | None) -> None:
    assert bearer_key(header) == found


def test_the_use_of_a_key_is_told_once_while_it_is_remembered(records: Records) -> None:
    told: list[uuid.UUID] = []

    async def used(caller: KeyCaller) -> None:
        told.append(caller.key_id)

    verifier = ApiKeyVerifier(records.find, used=used, clock=lambda: records.now, monotonic=lambda: records.uptime)
    key = records.make()

    async def scenario() -> None:
        await asyncio.gather(*(verifier.verify(str(key)) for _ in range(20)))
        assert told == [key.id]
        records.wait(REMEMBER)
        await verifier.verify(str(key))
        assert told == [key.id, key.id]
        for refused in (replace(key, secret="a" * 52), records.make(days=0)):
            with pytest.raises(Unauthenticated):
                await verifier.verify(str(refused))
        assert len(told) == 2

    asyncio.run(scenario())


def test_a_key_is_accepted_when_its_use_cannot_be_recorded(
    records: Records, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setattr(api_keys, "USE_SECONDS", 0.05)

    async def fails(_caller: KeyCaller) -> None:
        raise OSError("the database is away")

    async def hangs(_caller: KeyCaller) -> None:
        await asyncio.Event().wait()

    for used in (fails, hangs):
        key = records.make()
        verifier = ApiKeyVerifier(records.find, used=used, clock=lambda: records.now)
        assert asyncio.run(verifier.verify(str(key))).key_id == key.id
        assert key.secret not in caplog.text
    assert len(caplog.records) == 2
