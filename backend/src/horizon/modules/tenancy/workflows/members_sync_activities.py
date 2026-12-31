"""The activities of the daily comparison of members, on the identity worker's `horizon-identity` queue.

Metrics, which the alerts of infra/observability/alerts/members.yaml read. None names a tenant: the log does.

- `horizon.members_sync.last_success`: when a tenant's comparison last ended, in Unix seconds;
- `horizon.members_sync.runs`: comparisons by `outcome`;
- `horizon.members_sync.admins_lost`: tenants found without the tenant admins their list had.
"""

from __future__ import annotations

import logging
import random
import time
from collections.abc import Callable, Sequence
from datetime import timedelta
from enum import StrEnum
from typing import Any, Protocol

from opentelemetry import metrics
from sqlalchemy.exc import DBAPIError, SQLAlchemyError
from temporalio import activity
from temporalio.exceptions import ApplicationError, ApplicationErrorCategory

from horizon.core.auditing import audited, not_audited
from horizon.core.tenancy import TenantContext, current_tenant
from horizon.core.unit_of_work import UnitOfWork
from horizon.core.workflows.conventions import TenantScoped
from horizon.modules.audit.api import Actor
from horizon.modules.tenancy.application.members_sync import sync_members
from horizon.modules.tenancy.application.organizations import IdentityProviderRefused
from horizon.modules.tenancy.application.scim_access import ScimDirectory, look_again
from horizon.modules.tenancy.application.scim_group_access import tidy_groups
from horizon.modules.tenancy.application.sso_outsiders import OutsiderDirectory, delete_outsiders, settle_domains
from horizon.modules.tenancy.domain.errors import MembersSyncRefused, TenancyError
from horizon.modules.tenancy.workflows.members_sync import COMPARE, FAIL

COMPARED_AT_ONCE = 2  # per process: the changes that people ask for run on the same worker
BUSY = "busy"

logger = logging.getLogger("horizon.tenancy")


class DailyDirectory(OutsiderDirectory, ScimDirectory, Protocol):
    """The identity provider, as the day's work on a tenant's members needs it."""


class Outcome(StrEnum):
    UNCHANGED = "unchanged"
    CORRECTED = "corrected"
    CLOSED = "closed"
    REFUSED = "refused"  # a person must look first; nothing was changed
    FAILED = "failed"  # no attempt of the day could; nothing was changed


def _tenant() -> TenantContext:
    context = current_tenant()  # bound by the worker's interceptor from the verified grant
    if context is None:
        raise ApplicationError("no tenant context: activities run behind TenantGrantInterceptor", non_retryable=True)
    return context


class MembersSyncActivities:
    def __init__(self, unit_of_work: UnitOfWork, directory: DailyDirectory) -> None:
        self._unit_of_work = unit_of_work
        self._directory = directory
        self._running = 0
        meter = metrics.get_meter("horizon.members_sync")
        self._last_success = meter.create_gauge(
            "horizon.members_sync.last_success", unit="s", description="When a tenant's members were last compared"
        )
        self._runs = meter.create_counter("horizon.members_sync.runs", description="Comparisons of a tenant's members")
        self._admins_lost = meter.create_counter(
            "horizon.members_sync.admins_lost", description="Tenants found without the admins their list had"
        )
        for outcome in Outcome:  # each series starts at 0, so its first one is an increase
            self._runs.add(0, {"outcome": outcome.value})
        self._admins_lost.add(0)

    @activity.defn(name=COMPARE)
    @audited(
        "member.list_corrected",
        "sso.account_deleted",
        "member.deactivated",
        "member.reactivated",
        "member.deactivation_refused",
        "member.removed",
    )
    async def compare(self, _arg: TenantScoped) -> str:
        """Compare the tenant's list and correct it. Without room, give the slot back and come again."""
        if self._running >= COMPARED_AT_ONCE:
            later = timedelta(seconds=random.uniform(60, 300))  # noqa: S311 - spreads the attempts
            raise ApplicationError(
                "other tenants are being compared",
                type=BUSY,
                next_retry_delay=later,
                category=ApplicationErrorCategory.BENIGN,  # no failure for the workers' alerts to count
            )
        self._running += 1
        try:
            return (await self._compare(_tenant())).value
        finally:
            self._running -= 1

    async def _compare(self, context: TenantContext) -> Outcome:
        names = {"tenant_id": str(context.tenant_id)}
        try:
            actor = Actor.system(activity.info().workflow_id or "unknown")
            synced = await sync_members(self._unit_of_work, context, actor=actor, directory=self._directory)
            if not synced.closed:
                await settle_domains(self._unit_of_work, context, directory=self._directory)
                deleted = await delete_outsiders(self._unit_of_work, context, actor=actor, directory=self._directory)
                if deleted:
                    logger.warning("accounts outside the tenant's domains deleted", extra={**names, "count": deleted})
        except MembersSyncRefused as error:
            logger.error("members not compared: %s", error, extra=names)
            self._ended(Outcome.REFUSED)
            return Outcome.REFUSED
        except TenancyError as error:
            raise ApplicationError(str(error), type=error.code) from None
        except IdentityProviderRefused as error:
            raise ApplicationError(str(error), type="identity_provider_refused") from None
        except DBAPIError as error:  # without the database's own message, which may show a row
            state = getattr(error.orig, "sqlstate", None)
            raise ApplicationError(f"the database failed ({state})", type="database") from None
        if not synced.closed:
            await self._shut_out_the_inactive(context, actor)
            await self._tidy_groups(context)
        if synced.lost_its_admins:
            logger.error("the tenant has no tenant admin now", extra=names)
            self._admins_lost.add(1)
        outcome = Outcome.CLOSED if synced.closed else Outcome.CORRECTED if synced.corrections else Outcome.UNCHANGED
        logger.info("members compared", extra={**names, "members": synced.members, "corrections": synced.corrections})
        self._ended(outcome)
        return outcome

    async def _shut_out_the_inactive(self, context: TenantContext, actor: Actor) -> None:
        """Whoever the tenant's directory says is out and has access all the same (SCIM). A failure never undoes the
        comparison: the same people are looked at again tomorrow."""
        names = {"tenant_id": str(context.tenant_id)}
        try:
            found = await look_again(self._unit_of_work, context, actor=actor, directory=self._directory)
        except (TenancyError, IdentityProviderRefused, SQLAlchemyError) as error:  # the pool's timeout too
            logger.error("inactive people not all shut out", extra={**names, "error": type(error).__name__})
            return
        if found:
            logger.warning("inactive people who had access", extra={**names, "count": found})

    async def _tidy_groups(self, context: TenantContext) -> None:
        try:
            await tidy_groups(self._unit_of_work, context)
        except (TenancyError, SQLAlchemyError) as error:  # tomorrow again: nothing depends on it
            names = {"tenant_id": str(context.tenant_id), "error": type(error).__name__}
            logger.error("groups of the directory not tidied", extra=names)

    def _ended(self, outcome: Outcome) -> None:
        self._runs.add(1, {"outcome": outcome.value})
        self._last_success.set(time.time())

    @activity.defn(name=FAIL)
    @not_audited("says that the list was not compared; nothing changed")
    async def fail(self, _arg: TenantScoped) -> None:
        logger.error("members not compared today", extra={"tenant_id": str(_tenant().tenant_id)})
        self._runs.add(1, {"outcome": Outcome.FAILED.value})


def members_sync_activities(unit_of_work: UnitOfWork, directory: DailyDirectory) -> Sequence[Callable[..., Any]]:
    activities = MembersSyncActivities(unit_of_work, directory)
    return [activities.compare, activities.fail]
