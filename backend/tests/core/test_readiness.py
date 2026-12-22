import asyncio
import logging
from typing import Any, cast

import pytest
from botocore.exceptions import ClientError
from fastapi.testclient import TestClient

from horizon.core.database import create_database_engine
from horizon.core.grants import tenant_grants_from_settings
from horizon.core.http.access_tokens import AccessTokenVerifier
from horizon.core.platform.object_storage import BucketState, ObjectStorage
from horizon.core.readiness import OK, CheckOutcome, ReadinessCheck, object_storage_check
from horizon.core.settings import load_settings
from horizon.core.temporal import connect
from horizon.core.unit_of_work import UnitOfWork
from horizon.core.workflows.conventions import TenantWorkflows
from horizon.core.workflows.runs import StartedRuns
from horizon.entrypoints.api import _identity_check, _workflows_check, create_app


async def ok() -> CheckOutcome:
    return OK


async def broken() -> CheckOutcome:
    raise ConnectionRefusedError("connection refused by db.internal:5432")


async def hangs() -> CheckOutcome:
    await asyncio.sleep(30)
    return OK


def readyz(checks: dict[str, ReadinessCheck], monkeypatch: pytest.MonkeyPatch) -> tuple[int, Any]:
    monkeypatch.setenv("HORIZON_READINESS_TIMEOUT_SECONDS", "0.2")
    with TestClient(create_app(load_settings(), readiness_checks=checks)) as client:
        response = client.get("/readyz")
    return response.status_code, response.json()


def test_ready_when_all_checks_pass(monkeypatch: pytest.MonkeyPatch) -> None:
    status, body = readyz({"database": ok, "cache": ok, "object_storage": ok}, monkeypatch)

    assert status == 200
    assert body == {"status": "ready", "checks": {"database": "ok", "cache": "ok", "object_storage": "ok"}}


def test_not_ready_names_failed_and_timed_out_checks(monkeypatch: pytest.MonkeyPatch) -> None:
    status, body = readyz({"database": broken, "cache": hangs, "object_storage": ok}, monkeypatch)

    assert status == 503
    assert body == {"status": "not_ready", "checks": {"database": "failed", "cache": "timeout", "object_storage": "ok"}}
    assert "db.internal" not in str(body)


class FakeStorage(ObjectStorage):
    def __init__(self, state: BucketState | Exception) -> None:
        self.bucket = "horizon-lake-local"
        self._state = state

    async def bucket_state(self) -> BucketState:
        if isinstance(self._state, Exception):
            raise self._state
        return self._state


def test_missing_bucket_is_a_placeholder_not_a_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    storage = object_storage_check(FakeStorage(BucketState.MISSING), missing_bucket_is_ready=True)

    status, body = readyz({"database": ok, "object_storage": storage}, monkeypatch)

    assert status == 200
    assert body == {"status": "ready", "checks": {"database": "ok", "object_storage": "bucket_missing"}}


def test_missing_bucket_fails_outside_local_and_ci(monkeypatch: pytest.MonkeyPatch) -> None:
    storage = object_storage_check(FakeStorage(BucketState.MISSING), missing_bucket_is_ready=False)

    status, body = readyz({"object_storage": storage}, monkeypatch)

    assert status == 503
    assert body["checks"] == {"object_storage": "bucket_missing"}


def test_rejected_credentials_fail_even_locally(monkeypatch: pytest.MonkeyPatch) -> None:
    denied = ClientError({"Error": {"Code": "403", "Message": "Forbidden"}}, "HeadBucket")
    storage = object_storage_check(FakeStorage(denied), missing_bucket_is_ready=True)

    status, body = readyz({"object_storage": storage}, monkeypatch)

    assert status == 503
    assert body["checks"] == {"object_storage": "failed"}


class FakeS3Client:
    def __init__(self, error: ClientError | None) -> None:
        self.error = error

    def get_bucket_location(self, Bucket: str) -> None:  # noqa: N803 - boto3's parameter name
        if self.error:
            raise self.error


@pytest.mark.parametrize(
    ("code", "expected"),
    [(None, BucketState.PRESENT), ("404", BucketState.MISSING), ("NoSuchBucket", BucketState.MISSING)],
)
def test_bucket_state_maps_bucket_location_answers(code: str | None, expected: BucketState) -> None:
    error = ClientError({"Error": {"Code": code}}, "GetBucketLocation") if code else None
    storage = ObjectStorage(FakeS3Client(error), "horizon-lake-local")  # type: ignore[arg-type]

    assert asyncio.run(storage.bucket_state()) is expected


def test_deployed_settings_select_the_strict_bucket_rule(monkeypatch: pytest.MonkeyPatch) -> None:
    assert load_settings().is_local
    monkeypatch.setenv("HORIZON_ENVIRONMENT", "ci")
    assert load_settings().is_local
    for name, value in {
        "HORIZON_ENVIRONMENT": "production",
        "HORIZON_PG_HOST": "db",
        "HORIZON_PG_USER": "api_rt",
        "HORIZON_PG_PASSWORD": "x",
        "HORIZON_CACHE_URL": "redis://cache:6379/0",
        "HORIZON_S3_BUCKET": "lake",
        "HORIZON_LIMITS_SERIES_PER_RUN": "5000",
        "HORIZON_LIMITS_RUN_CONCURRENCY": "1",
        "HORIZON_LIMITS_TENANTS": "10",
        "HORIZON_LIMITS_UPLOAD_MB": "50",
    }.items():
        monkeypatch.setenv(name, value)
    assert not load_settings().is_local


def test_readiness_is_not_ready_before_startup() -> None:
    client = TestClient(create_app(load_settings(), readiness_checks={"database": ok}))  # no lifespan

    response = client.get("/readyz")

    assert response.status_code == 503
    assert response.json() == {"status": "not_ready", "checks": {}}


def test_missing_bucket_placeholder_warns_once(caplog: pytest.LogCaptureFixture) -> None:
    check = object_storage_check(FakeStorage(BucketState.MISSING), missing_bucket_is_ready=True)

    with caplog.at_level(logging.DEBUG, logger="horizon.readiness"):
        for _ in range(3):
            asyncio.run(check())

    assert [r.levelno for r in caplog.records] == [logging.WARNING, logging.DEBUG, logging.DEBUG]


def test_missing_bucket_fault_warns_every_time(caplog: pytest.LogCaptureFixture) -> None:
    check = object_storage_check(FakeStorage(BucketState.MISSING), missing_bucket_is_ready=False)

    with caplog.at_level(logging.DEBUG, logger="horizon.readiness"):
        for _ in range(2):
            asyncio.run(check())

    assert [r.levelno for r in caplog.records] == [logging.WARNING, logging.WARNING]


def test_preview_reports_unreachable_dependencies_as_placeholders(monkeypatch: pytest.MonkeyPatch) -> None:
    # The kind preview cluster runs the API alone: no PostgreSQL, Valkey or MinIO to reach.
    monkeypatch.setenv("HORIZON_ENVIRONMENT", "preview")

    status, body = readyz({"database": broken, "cache": hangs, "object_storage": ok}, monkeypatch)

    assert status == 200
    assert body == {
        "status": "ready",
        "checks": {"database": "unavailable", "cache": "unavailable", "object_storage": "ok"},
    }


def test_deployed_environment_reports_unset_dependencies_as_not_configured(deployed: None) -> None:

    with TestClient(create_app(load_settings())) as client:  # the real checks, built from the settings
        response = client.get("/readyz")

    assert response.status_code == 200
    assert response.json() == {
        "status": "ready",
        "checks": {
            "database": "not_configured",
            "cache": "not_configured",
            "object_storage": "not_configured",
            "identity": "not_configured",
            "workflows": "not_configured",
        },
    }


class _KeylessVerifier:
    """An identity provider that is unreachable: refreshing never yields signing keys."""

    has_keys = False

    async def refresh(self) -> None:
        return None


def keyless_identity_check() -> ReadinessCheck:
    return _identity_check(cast("AccessTokenVerifier", _KeylessVerifier()))


def test_preview_reports_an_identity_provider_without_keys_as_unavailable(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HORIZON_ENVIRONMENT", "preview")

    status, body = readyz({"identity": keyless_identity_check()}, monkeypatch)

    assert status == 200
    assert body == {"status": "ready", "checks": {"identity": "unavailable"}}


def test_an_identity_provider_without_keys_fails_outside_preview(monkeypatch: pytest.MonkeyPatch) -> None:
    status, body = readyz({"identity": keyless_identity_check()}, monkeypatch)

    assert status == 503
    assert body == {"status": "not_ready", "checks": {"identity": "failed"}}


def test_an_unreachable_temporal_is_shown_but_does_not_take_the_api_out() -> None:
    """Only the routes that start work need Temporal, and they answer 503 themselves: gating on it would turn a
    Temporal outage into an outage of the whole API."""

    async def outcome() -> CheckOutcome:
        settings = load_settings().model_copy(update={"temporal_address": "127.0.0.1:1"})
        grants = tenant_grants_from_settings(settings)
        assert grants is not None
        engine = create_database_engine(settings)  # connects to nothing: only the health is asked
        workflows = TenantWorkflows(
            await connect(settings, lazy=True), grants, StartedRuns.in_postgres(UnitOfWork(engine))
        )
        return await _workflows_check(workflows, timeout=0.5)()

    found = asyncio.run(outcome())
    assert (found.status, found.ready) == ("unavailable", True)
