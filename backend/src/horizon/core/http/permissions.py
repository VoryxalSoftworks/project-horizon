"""The permission a `/v1` route needs (08 §3): `dependencies=[Depends(require_permission(Permission.DATA_READ))]`.

A caller who does not hold it, by their roles or by what their API key was given, gets `403 forbidden`; a token
with no role of the API holds no permission and may call nothing that needs one. A route open to every signed-in
caller, whatever they may do, says so and why:
`dependencies=[Depends(no_permission_needed("reason"))]`. `convention_violations` lists every route that declares
neither, or both, and a test runs it on the real app, so a new endpoint without a declaration fails CI. Another
test names the open routes, so none is added unnoticed.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable

from horizon.core.http.errors import Forbidden, raises
from horizon.core.http.identity import Identity
from horizon.core.permissions import Permission

PermissionCheck = Callable[[Identity], Awaitable[None]]


def require_permission(permission: Permission) -> PermissionCheck:
    """A dependency that lets through only callers who hold `permission`."""
    if not isinstance(permission, Permission):
        raise ValueError(f"require_permission needs a Permission, not {permission!r}")

    @raises(Forbidden)
    async def check(identity: Identity) -> None:
        if permission not in identity.permissions:
            holder = "this API key does" if identity.is_key else "your roles do"
            raise Forbidden(f"{holder} not grant {permission}")

    check.required_permission = permission  # type: ignore[attr-defined]  # read by convention_violations
    return check


def declared_permission(call: object) -> Permission | None:
    """The permission a dependency requires, None for any other dependency."""
    permission = getattr(call, "required_permission", None)
    return permission if isinstance(permission, Permission) else None


def no_permission_needed(reason: str) -> Callable[[], Awaitable[None]]:
    """Marks a route that every signed-in user may call, with the reason. It still needs a valid access token."""
    if not reason.strip():
        raise ValueError("no_permission_needed needs a reason")

    async def declared() -> None:
        return None

    declared.no_permission_reason = reason  # type: ignore[attr-defined]  # read by convention_violations
    return declared


def is_open(call: object) -> bool:
    """Whether a dependency is a `no_permission_needed` declaration."""
    return hasattr(call, "no_permission_reason")
