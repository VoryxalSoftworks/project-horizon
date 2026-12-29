"""The activity of `scim_apply`, on the identity worker's `horizon-identity` queue (issue #134)."""

from __future__ import annotations

import random
from collections.abc import Callable, Sequence
from datetime import timedelta
from typing import Any

from sqlalchemy.exc import DBAPIError
from temporalio import activity
from temporalio.exceptions import ApplicationError, ApplicationErrorCategory

from horizon.core.auditing import audited
from horizon.core.tenancy import current_tenant
from horizon.core.unit_of_work import UnitOfWork
from horizon.core.workflows.conventions import TenantScoped
from horizon.modules.audit.api import Actor
from horizon.modules.tenancy.application.organizations import IdentityProviderRefused
from horizon.modules.tenancy.application.scim_access import ScimDirectory, apply_changes
from horizon.modules.tenancy.domain.errors import TenancyError
from horizon.modules.tenancy.workflows.scim_apply import APPLY

TENANTS_AT_ONCE = 2  # per process: each takes a few of the pool's connections, which other changes need too
BUSY = "busy"


class ScimActivities:
    def __init__(self, unit_of_work: UnitOfWork, directory: ScimDirectory) -> None:
        self._unit_of_work = unit_of_work
        self._directory = directory
        self._running = 0

    @activity.defn(name=APPLY)
    @audited("member.deactivated", "member.reactivated", "member.deactivation_refused", "member.removed")
    async def apply(self, _arg: TenantScoped) -> bool:
        """One batch. Whether more is left. Without room, give the slot back and come again."""
        context = current_tenant()  # bound by the worker's interceptor from the verified grant
        if context is None:
            raise ApplicationError(
                "no tenant context: activities run behind TenantGrantInterceptor", non_retryable=True
            )
        actor = Actor.system(activity.info().workflow_id or "unknown")
        if self._running >= TENANTS_AT_ONCE:
            raise ApplicationError(
                "other tenants' people are being changed",
                type=BUSY,
                next_retry_delay=timedelta(seconds=random.uniform(5, 30)),  # noqa: S311 - spreads the attempts
                category=ApplicationErrorCategory.BENIGN,  # no failure for the workers' alerts to count
            )
        self._running += 1
        try:
            return await apply_changes(self._unit_of_work, context, actor=actor, directory=self._directory)
        except TenancyError as error:
            raise ApplicationError(str(error), type=error.code) from None
        except IdentityProviderRefused as error:  # the members client, its secret or its roles
            raise ApplicationError(str(error), type="identity_provider_refused") from None
        except DBAPIError as error:  # without the database's own message, which may show a row
            state = getattr(error.orig, "sqlstate", None)
            raise ApplicationError(f"the database failed ({state})", type="database") from None
        finally:
            self._running -= 1


def scim_activities(unit_of_work: UnitOfWork, directory: ScimDirectory) -> Sequence[Callable[..., Any]]:
    return [ScimActivities(unit_of_work, directory).apply]
