"""Which failures of a commit Temporal retries, and which are final."""

import asyncio
import uuid
from types import SimpleNamespace
from typing import Any

import pytest
from temporalio.exceptions import ApplicationError
from temporalio.testing import ActivityEnvironment

from horizon.core.auditing import audited_actions
from horizon.core.tenancy import TenantContext
from horizon.modules.audit.api import Actor
from horizon.modules.catalog.api import InvalidAttributes, InvalidHierarchy, MasterDataRejected
from horizon.modules.ingestion.domain.errors import BatchNotFound
from horizon.modules.ingestion.domain.uploads import BatchStatus
from horizon.modules.ingestion.workflows import uploads


def failure(error: Exception, monkeypatch: pytest.MonkeyPatch) -> BaseException:
    """What the commit activity raises when committing the batch raises `error`."""

    async def fail(*_: Any, **__: Any) -> None:  # noqa: ANN401
        raise error

    monkeypatch.setattr(uploads, "commit_batch", fail)
    monkeypatch.setattr(uploads, "_tenant", lambda: TenantContext(uuid.uuid4()))
    monkeypatch.setattr(uploads, "_actor", lambda: Actor.operator("test"))
    activities = uploads.IngestionActivities(None, None)  # type: ignore[arg-type]  # the commit is replaced
    argument = SimpleNamespace(batch_id=str(uuid.uuid4()))  # all the activity reads of its input
    with pytest.raises(Exception) as raised:  # noqa: PT011 - the type is what the tests assert
        asyncio.run(ActivityEnvironment().run(activities.commit, argument))  # type: ignore[arg-type]
    return raised.value


@pytest.mark.parametrize(
    ("error", "code"),
    [
        (BatchNotFound("no such batch"), "batch_not_found"),
        (InvalidAttributes("attributes must be a JSON object"), "invalid_attributes"),
        (InvalidHierarchy("product: 1 nodes are not one level below their parent"), "invalid_hierarchy"),
        (MasterDataRejected("23514"), "master_data_rejected"),  # a check constraint
        (MasterDataRejected("22003"), "master_data_rejected"),  # a value out of range
    ],
)
def test_a_commit_that_cannot_succeed_is_not_retried(
    error: Exception, code: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    raised = failure(error, monkeypatch)
    assert isinstance(raised, ApplicationError) and raised.non_retryable and raised.type == code


@pytest.mark.parametrize("sqlstate", ["40P01", "57014", "08006", None])  # deadlock, timeout, connection lost
def test_a_commit_the_database_may_accept_later_is_retried(
    sqlstate: str | None, monkeypatch: pytest.MonkeyPatch
) -> None:
    error = MasterDataRejected(sqlstate)
    assert failure(error, monkeypatch) is error


def test_a_batch_the_catalog_refuses_ends_failed_without_a_retry(monkeypatch: pytest.MonkeyPatch) -> None:
    async def refused(*_: Any, **__: Any) -> SimpleNamespace:  # noqa: ANN401
        return SimpleNamespace(status=BatchStatus.FAILED)

    monkeypatch.setattr(uploads, "commit_batch", refused)
    monkeypatch.setattr(uploads, "_tenant", lambda: TenantContext(uuid.uuid4()))
    monkeypatch.setattr(uploads, "_actor", lambda: Actor.operator("test"))
    activities = uploads.IngestionActivities(None, None)  # type: ignore[arg-type]  # the commit is replaced
    argument = SimpleNamespace(batch_id=str(uuid.uuid4()))
    assert asyncio.run(ActivityEnvironment().run(activities.commit, argument)) == "failed"  # type: ignore[arg-type]
    assert "batch.failed" in (audited_actions(uploads.IngestionActivities.commit) or ())
