"""Public interface of the suppliers module (issue #145, ADR-0036): the suppliers of a tenant, the people who read for
them from outside, and the copies of a published plan that are sent to them.

This is the only file other modules may import (repository-structure §2, enforced by import-linter).

- `router` and `copies_router` are the customer's routes. The second needs the planning module's `last_published_plan`,
  which the entrypoint passes in.
- `portal` is what the supplier portal's own service asks the database (`horizon_portal`), as the role `supplier_rt`.
- The scheduler starts the workflows with `start_due_access` and `start_due_copies` for their rows of `core.due_work`.
  `account_activities` run on the identity worker, `copy_activities` where ClickHouse is.
- `SupplierAccountStore` erases the accounts that a closed tenant leaves without a customer.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from typing import Any, Protocol

from horizon.core.clickhouse import ClickHouse, Serving, TenantIdentities
from horizon.core.unit_of_work import UnitOfWork
from horizon.modules.suppliers.application.accounts import SupplierAccounts
from horizon.modules.suppliers.application.erasure import SupplierAccountStore
from horizon.modules.suppliers.domain.errors import SupplierAccessNotFound, SupplierCopyNotFound, SuppliersError
from horizon.modules.suppliers.domain.suppliers import CopyLine, Customer, SentCopy
from horizon.modules.suppliers.domain.work import ACCESS_KIND, COPIES_KIND
from horizon.modules.suppliers.http.copies import copies_router
from horizon.modules.suppliers.http.router import router
from horizon.modules.suppliers.infrastructure import portal
from horizon.modules.suppliers.workflows.activities import AccountActivities, CopyActivities
from horizon.modules.suppliers.workflows.starter import start_due_access, start_due_copies
from horizon.modules.suppliers.workflows.work import SupplierAccessWorkflow, SupplierCopiesWorkflow


class WorkerResources(Protocol):
    @property
    def unit_of_work(self) -> UnitOfWork: ...
    @property
    def clickhouse(self) -> ClickHouse | None: ...
    @property
    def identities(self) -> TenantIdentities | None: ...


def account_activities(unit_of_work: UnitOfWork, accounts: SupplierAccounts | None) -> Sequence[Callable[..., Any]]:
    """The activity of `SupplierAccessWorkflow`, for the identity worker."""
    return (AccountActivities(unit_of_work, accounts).see_to,)


def copy_activities(resources: WorkerResources) -> Sequence[Callable[..., Any]]:
    """The activities of `SupplierCopiesWorkflow`, for the workers that hold ClickHouse."""
    if resources.clickhouse is None or resources.identities is None:
        raise RuntimeError("copies for suppliers need ClickHouse: set HORIZON_CH_URL and HORIZON_CH_KEY")
    made = CopyActivities(resources.unit_of_work, Serving(resources.clickhouse, resources.identities))
    return (made.prepare, made.give_up)


__all__: list[str] = [
    "ACCESS_KIND",
    "COPIES_KIND",
    "CopyLine",
    "Customer",
    "SentCopy",
    "SupplierAccessNotFound",
    "SupplierAccessWorkflow",
    "SupplierAccountStore",
    "SupplierAccounts",
    "SupplierCopiesWorkflow",
    "SupplierCopyNotFound",
    "SuppliersError",
    "account_activities",
    "copies_router",
    "copy_activities",
    "portal",
    "router",
    "start_due_access",
    "start_due_copies",
]
