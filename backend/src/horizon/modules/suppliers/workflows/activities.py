"""The activities of the module's workflows, bound to a worker's clients (issue #145)."""

from __future__ import annotations

from collections.abc import Sequence

from sqlalchemy.exc import DBAPIError
from temporalio import activity
from temporalio.exceptions import ApplicationError

from horizon.core.auditing import audited
from horizon.core.clickhouse import RETRYABLE, ClickHouseError, Serving
from horizon.core.errors import HorizonError
from horizon.core.http.errors import ServingBusy
from horizon.core.tenancy import TenantContext, current_tenant
from horizon.core.unit_of_work import UnitOfWork
from horizon.core.workflows.conventions import TenantScoped
from horizon.core.workflows.projection_queue import heartbeats
from horizon.modules.audit.api import Actor
from horizon.modules.planning.api import ItemsOfPlan, read_plan_items
from horizon.modules.suppliers.application.accounts import AccountBeingDeleted, SupplierAccounts, see_to_people
from horizon.modules.suppliers.application.prepare import give_up, prepare_next
from horizon.modules.suppliers.domain.suppliers import Copy, Share, ShareItem
from horizon.modules.suppliers.workflows.work import GIVE_UP, PREPARE, SEE_TO_PEOPLE
from horizon.modules.tenancy.api import IdentityProviderRefused

_BUSY = RETRYABLE | {241}  # and a server that is short of memory for now


def _tenant() -> TenantContext:
    context = current_tenant()  # bound by the worker's interceptor from the verified grant
    if context is None:
        raise ApplicationError("no tenant context: activities run behind TenantGrantInterceptor", non_retryable=True)
    return context


def _actor() -> Actor:
    return Actor.system(activity.info().workflow_id or "unknown")


class AccountActivities:
    def __init__(self, unit_of_work: UnitOfWork, accounts: SupplierAccounts | None) -> None:
        self._unit_of_work = unit_of_work
        self._accounts = accounts

    @activity.defn(name=SEE_TO_PEOPLE)
    @audited("supplier_person.ended", "supplier_person.failed")
    async def see_to(self, _arg: TenantScoped) -> bool:
        """Accounts to make, to mail and to delete, a batch of one tenant. Whether more is left."""
        if self._accounts is None:  # tried again until somebody sets it: nobody reads anything meanwhile
            raise ApplicationError("the suppliers' accounts client is not configured", type="not_configured")
        try:
            return await see_to_people(self._unit_of_work, _tenant(), accounts=self._accounts, actor=_actor())
        except HorizonError as error:
            raise ApplicationError(str(error), type=error.code) from None
        except AccountBeingDeleted as error:
            raise ApplicationError(str(error), type="account_locked") from None
        except IdentityProviderRefused as error:  # the accounts client, its secret or its roles
            raise ApplicationError(str(error), type="identity_provider_refused") from None
        except DBAPIError as error:  # without the database's own message, which may show a row
            state = getattr(error.orig, "sqlstate", None)
            raise ApplicationError(f"the database failed ({state})", type="database") from None


class CopyActivities:
    def __init__(self, unit_of_work: UnitOfWork, serving: Serving) -> None:
        self._unit_of_work = unit_of_work
        self._serving = serving

    async def _read(self, context: TenantContext, copy: Copy, share: Share, items: Sequence[ShareItem]) -> ItemsOfPlan:
        return await read_plan_items(
            self._unit_of_work,
            self._serving,
            context,
            copy.plan_version_id,
            copy.edits_seq,
            [item.item_code for item in items],
            locations=share.locations,
            by_location=share.by_location,
            periods=share.periods,
        )

    @activity.defn(name=PREPARE)
    @audited("supplier_copy.failed")
    async def prepare(self, _arg: TenantScoped) -> bool:
        """One copy, or the end of the numbers of an old one. Whether more is left."""
        try:
            async with heartbeats():
                return await prepare_next(self._unit_of_work, _tenant(), self._read, actor=_actor())
        except ClickHouseError as error:
            raise ApplicationError(str(error), type="clickhouse", non_retryable=error.code not in _BUSY) from None
        except ServingBusy as error:
            raise ApplicationError(str(error), type=error.code) from None
        except HorizonError as error:  # asking again cannot change it
            raise ApplicationError(str(error), type=error.code, non_retryable=True) from None

    @activity.defn(name=GIVE_UP)
    @audited("supplier_copy.failed")
    async def give_up(self, _arg: TenantScoped) -> None:
        await give_up(self._unit_of_work, _tenant(), actor=_actor())
