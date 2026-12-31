"""The activity that copies the hashes of a support access's keys to ClickHouse (issue #596, ADR-0034). It uses a
ClickHouse user of its own, which only inserts them: a tenant's batch user runs one query at a time, and a long load
would hold the opening back."""

from __future__ import annotations

from collections.abc import Callable, Sequence
from typing import Any
from uuid import UUID

from temporalio import activity
from temporalio.exceptions import ApplicationError

from horizon.core.auditing import not_audited
from horizon.core.clickhouse import ClickHouse, ClickHouseError
from horizon.core.tenancy import current_tenant
from horizon.core.unit_of_work import UnitOfWork
from horizon.modules.tenancy.application.support_keys import SupportLoginMissing, copy_key_hashes
from horizon.modules.tenancy.workflows.support_keys import COPY, SupportKeysInput


class SupportKeysActivities:
    def __init__(self, unit_of_work: UnitOfWork, clickhouse: ClickHouse | None) -> None:
        self._unit_of_work = unit_of_work
        self._clickhouse = clickhouse

    @activity.defn(name=COPY)
    @not_audited("part of opening an access, whose approval and reads are in the tenant's log")
    async def copy(self, arg: SupportKeysInput) -> int:
        context = current_tenant()  # bound by the worker's interceptor from the verified grant
        if context is None:
            raise ApplicationError(
                "no tenant context: activities run behind TenantGrantInterceptor", non_retryable=True
            )
        if self._clickhouse is None:
            raise ApplicationError("support's numbers are in ClickHouse; set HORIZON_CH_*", non_retryable=True)
        try:
            return await copy_key_hashes(self._unit_of_work, self._clickhouse, context, UUID(arg.access_id))
        except SupportLoginMissing as error:
            raise ApplicationError(str(error), type="support_login_missing") from None
        except ClickHouseError as error:
            raise ApplicationError(str(error), type="clickhouse") from None


def support_keys_activities(unit_of_work: UnitOfWork, clickhouse: ClickHouse | None) -> Sequence[Callable[..., Any]]:
    return [SupportKeysActivities(unit_of_work, clickhouse).copy]
