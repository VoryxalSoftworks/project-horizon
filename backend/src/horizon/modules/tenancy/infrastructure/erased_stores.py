"""ClickHouse, the lake and Temporal as the erasure of a tenant uses them (ADR-0028)."""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass

from temporalio.client import Client

from horizon.core import clickhouse_erasure, lake_erasure
from horizon.core.clickhouse import ClickHouse, Credentials, TenantIdentities
from horizon.core.platform.object_storage import ObjectStorage
from horizon.core.tenancy import TenantContext
from horizon.core.workflows.ending import open_workflows, terminate_workflows
from horizon.modules.tenancy.domain.erasure import Held


@dataclass(frozen=True, slots=True)
class ClickHouseStore:
    clickhouse: ClickHouse
    admin: Credentials
    identities: TenantIdentities
    context: TenantContext
    name: str = "clickhouse"

    async def refusals(self) -> Sequence[str]:
        await clickhouse_erasure.check_sight(self.clickhouse, self.admin, self.identities, self.context)
        return ()

    async def traces(self) -> Sequence[str]:
        return await self.refusals()  # a count of nothing says nothing when the rows are hidden

    async def forget(self) -> None:
        await clickhouse_erasure.end_reads(self.clickhouse, self.admin, self.context)

    async def held(self) -> Held:
        return await clickhouse_erasure.count_rows(self.clickhouse, self.admin, self.context)

    async def erase(self, before_each: Callable[[], Awaitable[None]]) -> int:
        await clickhouse_erasure.end_loads(self.clickhouse, self.admin, self.context)
        erased = await clickhouse_erasure.erase_rows(self.clickhouse, self.admin, self.context, before_each)
        return sum(erased.values())


@dataclass(frozen=True, slots=True)
class LakeStore:
    storage: ObjectStorage
    context: TenantContext
    name: str = "lake"

    async def refusals(self) -> Sequence[str]:
        return ()  # `held` fails when the store does not answer or refuses the listing

    async def traces(self) -> Sequence[str]:
        if await lake_erasure.lingers(self.storage, self.context):
            return ["the lake still has old versions, delete markers or unfinished uploads: its lifecycle removes them"]
        return ()

    async def forget(self) -> None:
        """Nothing in the lake names a tenant but its objects."""

    async def held(self) -> Held:
        return await lake_erasure.count_objects(self.storage, self.context)

    async def erase(self, before_each: Callable[[], Awaitable[None]]) -> int:
        return await lake_erasure.erase_objects(self.storage, self.context, before_each)


@dataclass(frozen=True, slots=True)
class TemporalWorkflows:
    client: Client
    context: TenantContext

    async def open(self) -> Sequence[str]:
        return [each.split(":")[1] for each in await open_workflows(self.client, self.context)]

    async def terminate(self) -> int:
        return await terminate_workflows(self.client, self.context)
