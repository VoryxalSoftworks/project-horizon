"""Reading and changing a tenant's feature flags (issue #80).

Routes and worker activities ask the same way: `flag_enabled` for one flag, `feature_flags` for all of them.
The tenant's choices are one small read, kept 60 s in the tenant cache when one is given and dropped from it
once a change commits, so every process sees the change within a request.
"""

from __future__ import annotations

from pydantic import TypeAdapter

from horizon.core.cache import CachedResource, TenantCache
from horizon.core.tenancy import TenantContext
from horizon.core.unit_of_work import UnitOfWork
from horizon.modules.audit.api import Actor, record
from horizon.modules.tenancy.domain import flags
from horizon.modules.tenancy.domain.errors import FlagNotTenantChoice
from horizon.modules.tenancy.infrastructure.flags_table import read_choices, write_choice

CHOICES: CachedResource[dict[str, bool]] = CachedResource("tenancy.flag_choices", TypeAdapter(dict[str, bool]), ttl=60)


def _state(enabled: bool) -> str:
    return "on" if enabled else "off"


async def _choices(unit_of_work: UnitOfWork, context: TenantContext, cache: TenantCache | None) -> dict[str, bool]:
    async def load() -> dict[str, bool]:
        async with unit_of_work.transaction(context) as connection:
            return await read_choices(connection)

    return await load() if cache is None else await cache.get(CHOICES, context, load=load)


async def feature_flags(
    unit_of_work: UnitOfWork, context: TenantContext, environment: str, cache: TenantCache | None = None
) -> dict[str, bool]:
    """Every flag's state for the context's tenant in `environment`."""
    return flags.evaluate(flags.REGISTRY, environment, await _choices(unit_of_work, context, cache))


async def flag_enabled(
    unit_of_work: UnitOfWork, context: TenantContext, key: str, environment: str, cache: TenantCache | None = None
) -> bool:
    """Whether the flag `key` is on for the context's tenant. Raises FlagNotFound for a key that is not defined."""
    flag = flags.find(flags.REGISTRY, key)
    choice = (await _choices(unit_of_work, context, cache)).get(key) if flag.tenant_choice else None
    return flag.default(environment) if choice is None else choice


async def set_flag(
    unit_of_work: UnitOfWork,
    context: TenantContext,
    key: str,
    enabled: bool,
    *,
    actor: Actor,
    cache: TenantCache | None = None,
) -> None:
    """The tenant's choice for `key`, recorded as `feature_flag.changed` with the choice it replaces (`previous` is
    `default` when the tenant had made none, whatever the default was). Setting what is set records nothing.
    Raises FlagNotFound, or FlagNotTenantChoice for a flag set per environment."""
    flag = flags.find(flags.REGISTRY, key)
    if not flag.tenant_choice:
        raise FlagNotTenantChoice("this flag is set per environment, not by a tenant")
    async with unit_of_work.transaction(context) as connection:
        previous = await write_choice(connection, context.tenant_id, key, enabled)
        if previous is not enabled:
            details = {"state": _state(enabled), "previous": "default" if previous is None else _state(previous)}
            target = ("feature_flag", key)
            await record(connection, context.tenant_id, actor, "feature_flag.changed", target=target, details=details)
    if cache is not None:
        await cache.invalidate(CHOICES, context)
