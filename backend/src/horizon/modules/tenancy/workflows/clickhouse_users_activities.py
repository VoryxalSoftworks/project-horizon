"""The activity that makes a new tenant's ClickHouse users (issue #608), on a worker that holds the key of the
passwords."""

from __future__ import annotations

from collections.abc import Callable, Sequence
from typing import Any

from temporalio import activity
from temporalio.exceptions import ApplicationError

from horizon.core.auditing import not_audited
from horizon.core.clickhouse import ClickHouse, ClickHouseError, TenantIdentities
from horizon.core.platform.key_service import KeyServiceError
from horizon.core.tenancy import current_tenant
from horizon.core.unit_of_work import UnitOfWork
from horizon.core.workflows.conventions import TenantScoped
from horizon.modules.tenancy.application.clickhouse_users import make_users
from horizon.modules.tenancy.domain.errors import TenantNotActive
from horizon.modules.tenancy.workflows.clickhouse_users import MAKE


class ClickHouseUsersActivities:
    def __init__(
        self, unit_of_work: UnitOfWork, clickhouse: ClickHouse | None, identities: TenantIdentities | None
    ) -> None:
        self._unit_of_work = unit_of_work
        self._clickhouse = clickhouse
        self._identities = identities

    @activity.defn(name=MAKE)
    @not_audited("part of creating the tenant, whose log has tenant.created and tenant.requested")
    async def make(self, _arg: TenantScoped) -> None:
        context = current_tenant()  # bound by the worker's interceptor from the verified grant
        if context is None:
            raise ApplicationError(
                "no tenant context: activities run behind TenantGrantInterceptor", non_retryable=True
            )
        if self._clickhouse is None or self._identities is None:
            raise ApplicationError("tenants' users are made in ClickHouse; set HORIZON_CH_*", non_retryable=True)
        try:
            await make_users(self._unit_of_work, self._clickhouse, self._identities, context)
        except TenantNotActive as error:
            raise ApplicationError(str(error), type=error.code, non_retryable=True) from None
        except ClickHouseError as error:  # tried again whatever it is: the migration job may still make what is missing
            raise ApplicationError(str(error), type="clickhouse") from None
        except KeyServiceError as error:
            raise ApplicationError(str(error), type="key_service") from None


def clickhouse_users_activities(
    unit_of_work: UnitOfWork, clickhouse: ClickHouse | None, identities: TenantIdentities | None
) -> Sequence[Callable[..., Any]]:
    return [ClickHouseUsersActivities(unit_of_work, clickhouse, identities).make]
