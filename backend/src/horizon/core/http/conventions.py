"""What every `/v1` route declares, and the check that finds a route that does not.

Module routers are built with `api_router`, which puts every route behind the caller's identity and the rate
limits. Then each route declares the rest:
- a `POST` takes `Depends(idempotency)` (it creates a resource or starts a job) or
  `Depends(not_idempotent("reason"))`;
- a `GET` that lists answers a `CursorPage`, never a bare list;
- any method but `GET` is marked `audited(actions)` or `not_audited("reason")` (horizon.core.auditing);
- every route needs a permission, `Depends(require_permission(Permission.X))`, or says why every signed-in user
  may call it, `Depends(no_permission_needed("reason"))` (horizon.core.http.permissions);
- every route says how it keeps to the caller's data scope: `scope: CallerScope`, `Depends(whole_tenant)` or
  `Depends(no_planning_data("reason"))` (horizon.core.http.data_scope).

`convention_violations(app)` lists the routes that miss any of this; a test runs it on the real app, so a new
endpoint without the conventions fails CI.
"""

from __future__ import annotations

import types
import typing
from collections.abc import Callable, Iterable, Iterator, Mapping
from typing import Any

from fastapi import APIRouter, Depends, FastAPI
from fastapi.dependencies.models import Dependant
from fastapi.routing import APIRoute, APIWebSocketRoute, iter_route_contexts
from pydantic import BaseModel

from horizon.core.auditing import audited_actions
from horizon.core.http.data_scope import scope_declarations
from horizon.core.http.idempotency import idempotency
from horizon.core.http.identity import request_identity
from horizon.core.http.live import EVENTS, live_events
from horizon.core.http.pagination import CursorPage
from horizon.core.http.permissions import declared_permission, is_open
from horizon.core.http.rate_limits import rate_limit

PREFIX = "/v1"
OPERATIONAL = frozenset({"/healthz", "/readyz", "/version"})  # probes and deployment checks, outside the API
_FRAMEWORK = frozenset({"/openapi.json", "/docs", "/docs/oauth2-redirect", "/redoc"})


def api_router(**kwargs: Any) -> APIRouter:  # noqa: ANN401 - APIRouter's own keyword arguments
    """A module's router: under `/v1`, every route behind `request_identity` and `rate_limit`."""
    dependencies = [Depends(request_identity), Depends(rate_limit), *kwargs.pop("dependencies", [])]
    return APIRouter(prefix=PREFIX, dependencies=dependencies, **kwargs)


def calls(dependant: Dependant) -> Iterator[Callable[..., Any]]:
    """Every dependency `dependant` calls, nested ones included."""
    for sub in dependant.dependencies:
        if sub.call is not None:
            yield sub.call
        yield from calls(sub)


def _is_list(annotation: object) -> bool:
    """A collection type, also inside Optional / Union (`list[X] | None`)."""
    origin = typing.get_origin(annotation)
    if origin in (typing.Union, types.UnionType):
        return any(_is_list(arg) for arg in typing.get_args(annotation))
    kind = origin or annotation
    return (
        isinstance(kind, type)
        and issubclass(kind, Iterable)
        and not issubclass(kind, str | bytes | Mapping | BaseModel)
    )


def convention_violations(app: FastAPI) -> list[str]:
    """`METHOD path: what is missing`, for every route that misses a convention. Every route but the operational
    ones (`OPERATIONAL`) is an API route under `/v1`; no sub-app or websocket hides under it unchecked. The one socket
    is `horizon.core.http.live`, which checks the caller, the permission and the limits itself."""
    problems: list[str] = []
    # Route contexts, not `app.routes`: an included router is one entry there, and its routes carry the
    # router's prefix and dependencies only in their effective context.
    for route in iter_route_contexts(app.routes):
        path = route.path or ""
        original = route.original_route
        if path in OPERATIONAL or path in _FRAMEWORK:
            continue
        if isinstance(original, APIWebSocketRoute) and path == EVENTS and original.endpoint is live_events:
            continue
        if not isinstance(original, APIRoute):
            problems.append(f"{type(original).__name__} {path}: only API routes, built with api_router")
            continue
        for method in sorted(route.methods or ()):
            where = f"{method} {path}"
            if not path.startswith(PREFIX + "/"):
                problems.append(f"{where}: outside {PREFIX}")
                continue
            found = set(calls(route.dependant))
            if request_identity not in found or rate_limit not in found:
                problems.append(f"{where}: not built with api_router (identity and rate limits)")
            guarded = any(declared_permission(call) is not None for call in found)
            open_to_all = any(is_open(call) for call in found)
            if not guarded and not open_to_all:
                problems.append(f"{where}: declares neither a permission nor no_permission_needed(reason)")
            if guarded and open_to_all:
                problems.append(f"{where}: declares both a permission and no_permission_needed(reason)")
            scoped = scope_declarations(found)
            if not scoped:
                problems.append(f"{where}: does not say how it keeps to the caller's data scope")
            if len(scoped) > 1:
                problems.append(f"{where}: declares several ways to keep to the data scope ({', '.join(scoped)})")
            if (
                method == "POST"
                and idempotency not in found
                and not any(hasattr(call, "not_idempotent_reason") for call in found)
            ):
                problems.append(f"{where}: declares neither idempotency nor not_idempotent(reason)")
            if method not in ("GET", "HEAD") and audited_actions(original.endpoint) is None:
                problems.append(f"{where}: marked neither audited(actions) nor not_audited(reason)")
            model = route.response_model
            if method == "GET" and _is_list(model):
                problems.append(f"{where}: lists without CursorPage")
            if method == "GET" and isinstance(model, type) and issubclass(model, CursorPage):
                names = {param.name for param in _query_params(route.dependant)}
                if not {"limit", "cursor"} <= names:
                    problems.append(f"{where}: a CursorPage without page_params")
    return problems


def _query_params(dependant: Dependant) -> Iterator[Any]:
    yield from dependant.query_params
    for sub in dependant.dependencies:
        yield from _query_params(sub)
