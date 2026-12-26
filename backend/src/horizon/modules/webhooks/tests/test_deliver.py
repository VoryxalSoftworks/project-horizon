"""What the workflow does when an attempt breaks, without a server."""

from __future__ import annotations

import asyncio
import logging
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from temporalio import workflow
from temporalio.exceptions import ActivityError, ApplicationError, RetryState

from horizon.core.grants import TenantGrant
from horizon.core.workflows.interceptor import REJECTED
from horizon.modules.webhooks.workflows.deliver import DUE, DeliverInput, DueItem, WebhookDeliveryWorkflow

NOW = datetime(2026, 12, 25, tzinfo=UTC)
ITEMS = [DueItem("1", "broken"), DueItem("2", "well"), DueItem("3", "broken")]


def run(monkeypatch: pytest.MonkeyPatch, error_type: str | None) -> list[str]:
    """A run in which the endpoint `broken` fails with this error. Returns the deliveries it tried."""
    tried: list[str] = []

    async def activity(name: str, arg: Any, *_: object) -> object:  # noqa: ANN401
        if name == DUE:
            return [] if tried else ITEMS
        tried.append(arg.delivery_id)
        if arg.delivery_id == "2":
            return "delivered"
        error = ActivityError(
            "failed",
            scheduled_event_id=1,
            started_event_id=2,
            identity="",
            activity_type="",
            activity_id="",
            retry_state=RetryState.NON_RETRYABLE_FAILURE,
        )
        raise error from ApplicationError("no", type=error_type, non_retryable=True)

    monkeypatch.setattr(workflow, "now", lambda: NOW)
    monkeypatch.setattr(workflow, "logger", logging.getLogger("test"))
    made = WebhookDeliveryWorkflow()
    monkeypatch.setattr(made, "_run", activity)
    arg = DeliverInput(grant=object.__new__(TenantGrant))
    asyncio.run(made._send_due(arg, NOW + timedelta(minutes=1)))
    return tried


def test_an_attempt_that_breaks_costs_only_its_endpoint_the_turn(monkeypatch: pytest.MonkeyPatch) -> None:
    assert run(monkeypatch, None) == ["1", "2"]


def test_a_refused_grant_ends_the_run(monkeypatch: pytest.MonkeyPatch) -> None:
    with pytest.raises(ActivityError):
        run(monkeypatch, REJECTED)
