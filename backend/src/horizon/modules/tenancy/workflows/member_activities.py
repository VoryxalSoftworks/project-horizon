"""The member change activities, on the identity worker's `horizon-identity` queue."""

from __future__ import annotations

from collections.abc import Callable, Sequence
from typing import Any
from uuid import UUID

from temporalio import activity
from temporalio.exceptions import ApplicationError

from horizon.core.auditing import audited, not_audited
from horizon.core.tenancy import TenantContext, current_tenant
from horizon.core.unit_of_work import UnitOfWork
from horizon.modules.audit.api import Actor
from horizon.modules.tenancy.application.member_changes import MembersDirectory, apply_change, fail_change
from horizon.modules.tenancy.application.organizations import IdentityProviderRefused
from horizon.modules.tenancy.domain.errors import MemberChangeNotFound
from horizon.modules.tenancy.domain.members import ChangeStatus
from horizon.modules.tenancy.workflows.member_change import APPLY, FAIL, MemberChangeInput

NOT_MADE = "change_not_made"  # the code of a change that no attempt could make; the log says why


def _tenant() -> TenantContext:
    context = current_tenant()  # bound by the worker's interceptor from the verified grant
    if context is None:
        raise ApplicationError("no tenant context: activities run behind TenantGrantInterceptor", non_retryable=True)
    return context


class MemberChangeActivities:
    def __init__(self, unit_of_work: UnitOfWork, directory: MembersDirectory) -> None:
        self._unit_of_work = unit_of_work
        self._directory = directory

    @activity.defn(name=APPLY)
    @audited("member.invited", "member.roles_changed", "member.removed")
    async def apply(self, arg: MemberChangeInput) -> str:
        try:
            status = await apply_change(
                self._unit_of_work,
                _tenant(),
                UUID(arg.change_id),
                actor=Actor.system(activity.info().workflow_id or "unknown"),
                directory=self._directory,
            )
        except MemberChangeNotFound as error:
            raise ApplicationError(str(error), type=error.code, non_retryable=True) from None
        except IdentityProviderRefused as error:  # the members client, its secret or its roles: a person must look
            raise ApplicationError(str(error), type="identity_provider_refused", non_retryable=True) from None
        return status.value

    @activity.defn(name=FAIL)
    @not_audited("says that a change was not made; the request for it is audited")
    async def fail(self, arg: MemberChangeInput) -> str:
        try:
            await fail_change(self._unit_of_work, _tenant(), UUID(arg.change_id), NOT_MADE)
        except MemberChangeNotFound as error:
            raise ApplicationError(str(error), type=error.code, non_retryable=True) from None
        return ChangeStatus.FAILED.value


def member_activities(unit_of_work: UnitOfWork, directory: MembersDirectory) -> Sequence[Callable[..., Any]]:
    activities = MemberChangeActivities(unit_of_work, directory)
    return [activities.apply, activities.fail]
