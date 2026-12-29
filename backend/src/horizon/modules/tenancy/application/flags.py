"""Reading and changing a tenant's feature flags (issues #80 and #549).

Routes and worker activities ask the same way: `flag_enabled` for one flag, `feature_flags` for all of them. The admin
console sees who decided each with `read_flag_states`, and decides one with `decide_flag`.

A change is followed within `FOLLOWED_WITHIN`. What was said of a tenant's flags is one small read, kept in the tenant
cache when one is given. A tenant's own change drops it once it commits, so every process sees that within a request.
The console holds no credential of the cache (ADR-0031) and cannot drop it, so a decision of the platform waits for the
kept answer to end. The oldest one was read just before the change, by a statement that took the database's time limit,
and is kept for the TTL and its jitter: a test adds the three. A worker has no cache and asks the database each time.
"""

from __future__ import annotations

from collections.abc import Callable

from pydantic import TypeAdapter

from horizon.core.cache import CachedResource, TenantCache
from horizon.core.tenancy import TenantContext
from horizon.core.unit_of_work import UnitOfWork
from horizon.modules.audit import api as audit
from horizon.modules.tenancy.application.tenants import refuse_erased_in
from horizon.modules.tenancy.domain import flags
from horizon.modules.tenancy.domain.errors import FlagNotTenantChoice
from horizon.modules.tenancy.domain.flags import FlagState, PlatformDecision, Said
from horizon.modules.tenancy.infrastructure.flags_table import (
    hold_decision,
    is_decided,
    read_choices,
    read_decisions,
    read_said,
    write_choice,
    write_decision,
)

FOLLOWED_WITHIN = 60.0  # seconds from a change to the last answer that does not know it
SAID: CachedResource[Said] = CachedResource("tenancy.flags_said", TypeAdapter(Said), ttl=25)
FLAG = "feature_flag"  # the type of an event's target


def _state(enabled: bool) -> str:
    return "on" if enabled else "off"


async def _said(unit_of_work: UnitOfWork, context: TenantContext, cache: TenantCache | None) -> Said:
    async def load() -> Said:
        async with unit_of_work.transaction(context) as connection:
            return await read_said(connection)

    return await load() if cache is None else await cache.get(SAID, context, load=load)


async def feature_flags(
    unit_of_work: UnitOfWork, context: TenantContext, environment: str, cache: TenantCache | None = None
) -> dict[str, bool]:
    """Every flag's state for the context's tenant in `environment`."""
    return flags.evaluate(flags.REGISTRY, environment, await _said(unit_of_work, context, cache))


async def flag_enabled(
    unit_of_work: UnitOfWork, context: TenantContext, key: str, environment: str, cache: TenantCache | None = None
) -> bool:
    """Whether the flag `key` is on for the context's tenant. Raises FlagNotFound for a key that is not defined."""
    flag = flags.find(flags.REGISTRY, key)
    return flags.decide(flag, environment, await _said(unit_of_work, context, cache)).enabled


async def set_flag(
    unit_of_work: UnitOfWork,
    context: TenantContext,
    key: str,
    enabled: bool,
    *,
    actor: audit.Actor,
    cache: TenantCache | None = None,
) -> None:
    """The tenant's choice for `key`, recorded as `feature_flag.changed` with the choice it replaces (`previous` is
    `default` when the tenant had made none, whatever the default was). Setting what is set records nothing.
    Raises FlagNotFound, or FlagNotTenantChoice for a flag set per environment, or one that the platform decides for
    the tenant: the choice would change nothing. A decision made at the same moment wins over the choice all the same.
    """
    flag = flags.find(flags.REGISTRY, key)
    if not flag.tenant_choice:
        raise FlagNotTenantChoice("this flag is set per environment, not by a tenant")
    async with unit_of_work.transaction(context) as connection:
        if await is_decided(connection, key):
            raise FlagNotTenantChoice("the Horizon team decides this flag for the tenant")
        previous = await write_choice(connection, context.tenant_id, key, enabled)
        if previous is not enabled:
            details = {"state": _state(enabled), "previous": "default" if previous is None else _state(previous)}
            await audit.record(
                connection, context.tenant_id, actor, "feature_flag.changed", target=(FLAG, key), details=details
            )
    if cache is not None:
        await cache.invalidate(SAID, context)


async def read_flag_states(unit_of_work: UnitOfWork, context: TenantContext, environment: str) -> list[FlagState]:
    """Every flag for the context's tenant, in key order, with who decided it. Read from the database, never cached."""
    async with unit_of_work.transaction(context) as connection:
        choices, decisions = await read_choices(connection), await read_decisions(connection)
    return [
        flags.state_of(flag, environment, choices, decisions.get(flag.key, PlatformDecision()))
        for flag in sorted(flags.REGISTRY, key=lambda flag: flag.key)
    ]


async def decide_flag(
    unit_of_work: UnitOfWork,
    context: TenantContext,
    key: str,
    enabled: bool | None,
    environment: str,
    *,
    check_version: Callable[[str], None],
    actor: audit.Actor,
) -> FlagState:
    """The platform turns any flag on or off for the context's tenant, or gives the decision back (None).

    `check_version` gets the version of the platform's decision, under its lock, and raises when the caller saw another.
    The change is recorded as `platform_flag.changed` with the decision it replaces. Deciding what is decided changes
    and records nothing. Raises FlagNotFound, or TenantErased for a tenant whose data is being erased, or was."""
    flag = flags.find(flags.REGISTRY, key)
    async with unit_of_work.transaction(context) as connection:
        await refuse_erased_in(connection, context)
        decision = await hold_decision(connection, context.tenant_id, key)
        check_version(decision.tag)
        if decision.enabled is not enabled:
            previous, decision = decision, PlatformDecision(enabled, decision.version + 1)
            await write_decision(connection, context.tenant_id, key, decision)
            details = {
                "decision": "none" if enabled is None else _state(enabled),
                "previous": "none" if previous.enabled is None else _state(previous.enabled),
            }
            await audit.record(
                connection, context.tenant_id, actor, "platform_flag.changed", target=(FLAG, key), details=details
            )
        return flags.state_of(flag, environment, await read_choices(connection), decision)
