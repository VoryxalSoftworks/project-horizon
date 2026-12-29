"""How a `/v1` route keeps to the caller's data scope (issue #562, 08-multi-tenancy-and-security §3). Each one declares
one of three:

- `scope: CallerScope`, **inside**: it reads and changes only what is inside the caller's scope. The parameter is the
  scope, None for a caller who has none, and the handler passes it on.
- `Depends(whole_tenant)`: what it answers or does covers the whole tenant, so a limited caller is refused.
- `Depends(no_planning_data("reason"))`: it has no planning data.

`convention_violations` lists every route that declares none of them, or several, and a test runs it on the real app.
The scope is read for each request, so a change counts from the next one. An API key has none: only tenant admins make
keys, and a key is of the tenant.
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Awaitable, Callable
from typing import Annotated

from fastapi import Depends, Request

from horizon.core.data_scope import DataScope, use_scope
from horizon.core.errors import HorizonError
from horizon.core.http.errors import raises
from horizon.core.http.identity import Identity, RequestIdentity
from horizon.core.unit_of_work import UnitOfWork

# The tenancy module has the scopes, and `core` imports no module, so the entrypoint passes this in.
FindScope = Callable[[UnitOfWork, RequestIdentity], Awaitable[DataScope | None]]


class OutsideDataScope(HorizonError):
    """The caller's data scope does not cover all of this: it is outside, or it is about the whole tenant."""

    code = "outside_data_scope"
    status = 403
    title = "Outside your data scope"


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


@raises()
async def caller_scope(request: Request, identity: Identity) -> AsyncIterator[DataScope | None]:
    """The caller's scope, bound for the rest of the request (`horizon.core.data_scope`)."""
    scope = await _scope_of(request, identity)
    with use_scope(scope):
        yield scope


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


CallerScope = Annotated[DataScope | None, Depends(caller_scope)]


def scope_declarations(found: set[Callable[..., object]]) -> list[str]:
    """Which of the three the dependencies of a route declare."""
    declared = [name for name, call in (("inside", caller_scope), ("whole tenant", whole_tenant)) if call in found]
    return declared + ["no planning data" for call in found if hasattr(call, "no_planning_data_reason")]
