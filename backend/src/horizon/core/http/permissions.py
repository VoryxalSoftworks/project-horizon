"""The permission a `/v1` route needs (08 §3): `dependencies=[Depends(require_permission(Permission.DATA_READ))]`.

A caller whose roles do not grant it gets `403 forbidden`; a token with no role of the API holds no permission
and may call nothing. `convention_violations` lists every route that declares no permission, and a test runs it
on the real app, so a new endpoint without one fails CI.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable

from horizon.core.http.errors import Forbidden, raises
from horizon.core.http.identity import Identity
from horizon.core.permissions import Permission, permissions_for

PermissionCheck = Callable[[Identity], Awaitable[None]]


def require_permission(permission: Permission) -> PermissionCheck:
    """A dependency that lets through only callers whose roles grant `permission`."""
    if not isinstance(permission, Permission):
        raise ValueError(f"require_permission needs a Permission, not {permission!r}")

    @raises(Forbidden)
    async def check(identity: Identity) -> None:
        if permission not in permissions_for(identity.roles):
            raise Forbidden(f"your roles do not grant {permission}")

    check.required_permission = permission  # type: ignore[attr-defined]  # read by convention_violations
    return check


def declared_permission(call: object) -> Permission | None:
    """The permission a dependency requires, None for any other dependency."""
    permission = getattr(call, "required_permission", None)
    return permission if isinstance(permission, Permission) else None
