"""How a `/v1` route keeps to the caller's data scope (issue #562, 08-multi-tenancy-and-security §3). Each one declares
one of three:

- `Depends(inside)`: it reads and changes only what is inside the caller's scope. The scope is bound for the request
  (`horizon.core.data_scope`): the queries of the serving store take it from there, and are refused without it.
- `Depends(whole_tenant)`: what it answers or does covers the whole tenant, so a limited caller is refused.
- `Depends(no_planning_data("reason"))`: it has no planning data.

`convention_violations` lists every route that declares none of them, or several, and a test runs it on the real app.
The scope is read for each request, so a change counts from the next one. An API key has none: only tenant admins make
keys, and a key is of the tenant.
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Awaitable, Callable, Mapping
from uuid import UUID

from fastapi import Request

from horizon.core.data_scope import DataScope, Dimension, use_scope
from horizon.core.errors import HorizonError, RetryLater
from horizon.core.http.errors import WorkflowsUnavailable, raises
from horizon.core.http.identity import Identity, RequestIdentity
from horizon.core.unit_of_work import UnitOfWork

# The tenancy module has the scopes, and `core` imports no module, so the entrypoint passes this in.
FindScope = Callable[[UnitOfWork, RequestIdentity], Awaitable[DataScope | None]]
# And the planning module has the hierarchy versions that are in the serving store.
FindScopeVersions = Callable[[Request, RequestIdentity, DataScope], Awaitable[Mapping[Dimension, UUID]]]


class OutsideDataScope(HorizonError):
    """The caller's data scope does not cover all of this: it is outside, or it is about the whole tenant."""

    code = "outside_data_scope"
    status = 403
    title = "Outside your data scope"


class DataScopeNotReady(RetryLater):
    """The newest version of a hierarchy that the caller's scope names is still being loaded; the load has been asked
    for."""

    code = "data_scope_not_ready"
    status = 503
    title = "Your data scope is being prepared"


async def _scope_of(request: Request, identity: RequestIdentity) -> DataScope | None:
    if identity.is_key:
        return None
    find = getattr(request.app.state, "find_data_scope", None)
    work = getattr(request.app.state, "unit_of_work", None)
    if find is None:  # never "no scope": that would show everything
        raise RuntimeError("the API was created without a way to read data scopes")
    if not isinstance(work, UnitOfWork):
        raise RuntimeError("the API has no database configured")
    found: DataScope | None = await find(work, identity)
    return found


@raises(DataScopeNotReady, WorkflowsUnavailable)
async def inside(request: Request, identity: Identity) -> AsyncIterator[None]:
    """Binds the caller's scope for the rest of the request."""
    scope = await _scope_of(request, identity)
    found: Mapping[Dimension, UUID] | None = None

    async def newest() -> Mapping[Dimension, UUID]:
        nonlocal found
        if found is None:  # once: every query of a request reads the same versions
            assert scope is not None  # noqa: S101 - asked only while a scope is bound
            found = await _versions_of(request, identity, scope)
        return found

    with use_scope(scope, newest):
        yield


async def _versions_of(request: Request, identity: RequestIdentity, scope: DataScope) -> Mapping[Dimension, UUID]:
    find: FindScopeVersions | None = getattr(request.app.state, "find_scope_versions", None)
    if find is None:
        raise RuntimeError("the API was created without a way to find the hierarchy versions of a data scope")
    return await find(request, identity, scope)


@raises(OutsideDataScope)
async def whole_tenant(request: Request, identity: Identity) -> None:
    """Refuses a caller who has a data scope."""
    if await _scope_of(request, identity) is not None:
        raise OutsideDataScope("this covers the whole tenant, and you see a part of it")


def no_planning_data(reason: str) -> Callable[[], Awaitable[None]]:
    """Marks a route that neither shows nor changes planning data, with the reason."""
    if not reason.strip():
        raise ValueError("no_planning_data needs a reason")

    async def declared() -> None:
        return None

    declared.no_planning_data_reason = reason  # type: ignore[attr-defined]  # read by convention_violations
    return declared


def scope_declarations(found: set[Callable[..., object]]) -> list[str]:
    """Which of the three the dependencies of a route declare."""
    declared = [name for name, call in (("inside", inside), ("whole tenant", whole_tenant)) if call in found]
    return declared + ["no planning data" for call in found if hasattr(call, "no_planning_data_reason")]
