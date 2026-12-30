"""One workflow of each queue with a worker of its own ends (#510), for the CI `preview` job
(infra/scripts/preview-workflow.sh). Around the workflow check (`workflow.py`), whose forecast run is the event that
the default worker hands on, the notifications worker mails and the webhooks worker sends:

- `webhook`: before the run, as a tenant admin, registers a webhook at an address that cannot exist;
- `invitation`: as a tenant admin, invites a member, which the identity worker does. Keycloak's mail to them arrives;
- `after`: makes the tenant's daily usage, daily audit and purges due now, as the local database's administrator, and
  waits until Temporal has a completed workflow of the tenant on every queue and the run's mail has arrived. A workflow
  that ended in any other way fails the check.

    python tests/migrations/queues.py webhook|invitation --tenant ID --api-url ... --token-file ...
    python tests/migrations/queues.py after --tenant ID
"""

from __future__ import annotations

import argparse
import asyncio
import sys
import time
import uuid
from collections.abc import Awaitable, Callable, Iterable
from pathlib import Path

import httpx
from sqlalchemy import text
from temporalio.client import Client

from horizon.core.database import create_database_engine
from horizon.core.db_roles import ADMIN
from horizon.core.settings import load_settings
from horizon.core.workflows import grant_runs_purge, idempotency_purge
from horizon.core.workflows.conventions import DEFAULT_TASK_QUEUE
from horizon.modules.audit import api as audit
from horizon.modules.billing import api as billing
from horizon.modules.notifications import api as notifications
from horizon.modules.notifications.domain.notices import NoticeKind
from horizon.modules.notifications.domain.templates import TEMPLATES
from horizon.modules.tenancy import api as tenancy
from horizon.modules.webhooks import api as webhooks

QUEUES = (
    DEFAULT_TASK_QUEUE,
    billing.BILLING_TASK_QUEUE,
    audit.AUDIT_TASK_QUEUE,
    notifications.NOTIFICATIONS_TASK_QUEUE,
    webhooks.WEBHOOKS_TASK_QUEUE,
    tenancy.IDENTITY_TASK_QUEUE,
)
DUE_NOW = (billing.DAILY_KIND, audit.AUDIT_KIND, idempotency_purge.KIND, grant_runs_purge.KIND)
MAILPIT = "http://127.0.0.1:8025"
WAIT_SECONDS = 150.0  # a tick of the scheduler (30 s) for the event, one for its mail and webhook, and the work


class CheckFailed(Exception):
    pass


def pending(found: Iterable[tuple[str, str, str]]) -> list[str]:
    """The queues without a completed workflow yet, of (queue, workflow id, status). Raises when one ended otherwise."""
    done: set[str] = set()
    for queue, workflow, status in found:
        if status not in {"RUNNING", "COMPLETED", "CONTINUED_AS_NEW"}:
            raise CheckFailed(f"{queue}: the workflow {workflow} is {status}")
        if status == "COMPLETED":
            done.add(queue)
    return [queue for queue in QUEUES if queue not in done]


async def _until_none(what: Callable[[], Awaitable[list[str]]]) -> None:
    deadline = time.monotonic() + WAIT_SECONDS
    while missing := await what():
        if time.monotonic() > deadline:
            raise CheckFailed(f"after {WAIT_SECONDS:.0f} s, still waiting for: {', '.join(missing)}")
        await asyncio.sleep(1)


async def _mails(http: httpx.AsyncClient) -> list[tuple[str, str]]:
    """(recipient, subject) of what the mail server of the local stack caught."""
    answer = (await http.get(f"{MAILPIT}/api/v1/messages", params={"limit": 200})).raise_for_status().json()
    return [(to["Address"], message["Subject"]) for message in answer["messages"] for to in message["To"]]


async def webhook(api_url: str, token: str) -> None:
    async with httpx.AsyncClient(base_url=api_url, headers={"Authorization": f"Bearer {token}"}, timeout=30) as api:
        # `.invalid` never resolves (RFC 2606): the delivery fails, and nothing leaves the runner.
        body = {"url": "https://receiver.invalid/horizon", "events": ["forecast_run.completed"]}
        (await api.post("/v1/webhooks", json=body)).raise_for_status()  # its answer has the secret: never printed


async def invitation(tenant: uuid.UUID, api_url: str, token: str) -> None:
    invited = f"invited-{tenant}@example.test"
    async with (
        httpx.AsyncClient(timeout=30) as mail,
        httpx.AsyncClient(base_url=api_url, headers={"Authorization": f"Bearer {token}"}, timeout=30) as api,
    ):
        body: dict[str, object] = {"email": invited, "roles": ["viewer"]}
        asked = await api.post("/v1/invitations", json=body, headers={"Idempotency-Key": str(uuid.uuid4())})
        change = f"/v1/member-changes/{asked.raise_for_status().json()['id']}"

        async def missing() -> list[str]:
            found = (await api.get(change)).raise_for_status().json()
            if found["status"] == "failed":
                raise CheckFailed(f"the invitation failed: {found['error_code']}")
            if found["status"] != "done":
                return ["the identity worker"]
            return [] if any(to == invited for to, _ in await _mails(mail)) else ["the invitation's mail"]

        await _until_none(missing)


async def after(tenant: uuid.UUID) -> None:
    engine = create_database_engine(load_settings(local_database_role=ADMIN))
    try:
        async with engine.begin() as connection:
            due = await connection.execute(
                text(
                    "UPDATE core.due_work SET due_at = now(), leased_until = NULL "
                    "WHERE tenant_id = :tenant AND kind = ANY(:kinds) AND due_at > now()"
                ),
                {"tenant": tenant, "kinds": list(DUE_NOW)},
            )
            print(f"{due.rowcount} row(s) of work made due")
    finally:
        await engine.dispose()
    settings = load_settings()
    assert settings.temporal_address is not None and settings.temporal_namespace is not None
    client = await Client.connect(settings.temporal_address, namespace=settings.temporal_namespace)  # reads no payload
    subjects = {template.subject for template in TEMPLATES[NoticeKind.RUN_COMPLETED].values()}

    async with httpx.AsyncClient(timeout=30) as mail:

        async def missing() -> list[str]:
            found = [
                (each.task_queue, each.id, each.status.name if each.status is not None else "UNKNOWN")
                async for each in client.list_workflows(" OR ".join(f"TaskQueue = '{queue}'" for queue in QUEUES))
                if each.id.startswith(f"t-{tenant}:")
            ]
            mailed = any(subject in subjects for _, subject in await _mails(mail))
            return pending(found) + ([] if mailed else ["the mail of the run"])

        await _until_none(missing)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Check that the deployed workers of every queue finish a workflow.")
    parser.add_argument("step", choices=("webhook", "invitation", "after"))
    parser.add_argument("--tenant", type=uuid.UUID, required=True)
    parser.add_argument("--api-url", help="(webhook, invitation)")
    parser.add_argument(
        "--token-file", type=Path, help="a file holding a tenant admin's access token (webhook, invitation)"
    )
    arguments = parser.parse_args(argv)
    try:
        if arguments.step == "webhook":
            asyncio.run(webhook(arguments.api_url, arguments.token_file.read_text().strip()))
            print("a webhook is registered")
        elif arguments.step == "invitation":
            asyncio.run(invitation(arguments.tenant, arguments.api_url, arguments.token_file.read_text().strip()))
            print("the identity worker invited a member, and the mail arrived")
        else:
            asyncio.run(after(arguments.tenant))
            print(f"a workflow ended on each of {', '.join(QUEUES)}, and the run's mail arrived")
    except (httpx.HTTPError, CheckFailed) as error:
        print(f"queues check failed: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
