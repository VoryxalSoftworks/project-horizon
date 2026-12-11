"""What every `/v1` route declares, and the check that finds a route that does not.

Module routers are built with `api_router`, which puts every route behind the caller's identity and the rate
limits. Then each route declares the rest:
- a `POST` takes `Depends(idempotency)` (it creates a resource or starts a job) or
  `Depends(not_idempotent("reason"))`;
- a `GET` that lists answers a `CursorPage`, never a bare list.

`convention_violations(app)` lists the routes that miss any of this; a test runs it on the real app, so a new
endpoint without the conventions fails CI.
"""

from __future__ import annotations

import typing
from collections.abc import Callable, Iterator
from typing import Any

from fastapi import APIRouter, Depends, FastAPI
from fastapi.dependencies.models import Dependant
from fastapi.routing import APIRoute, iter_route_contexts

from horizon.core.http.idempotency import idempotency
from horizon.core.http.identity import request_identity
from horizon.core.http.pagination import CursorPage
from horizon.core.http.rate_limits import rate_limit

PREFIX = "/v1"


def api_router(**kwargs: Any) -> APIRouter:  # noqa: ANN401 - APIRouter's own keyword arguments
    """A module's router: under `/v1`, every route behind `request_identity` and `rate_limit`."""
    dependencies = [Depends(request_identity), Depends(rate_limit), *kwargs.pop("dependencies", [])]
    return APIRouter(prefix=PREFIX, dependencies=dependencies, **kwargs)


def _calls(dependant: Dependant) -> Iterator[Callable[..., Any]]:
    for sub in dependant.dependencies:
        if sub.call is not None:
            yield sub.call
        yield from _calls(sub)


def _is_list(annotation: object) -> bool:
    origin = typing.get_origin(annotation)
    return annotation in (list, tuple, set) or origin in (list, tuple, set, typing.Sequence)


def convention_violations(app: FastAPI) -> list[str]:
    """`METHOD path: what is missing`, for every `/v1` route that misses a convention."""
    problems: list[str] = []
    # Route contexts, not `app.routes`: an included router is one entry there, and its routes carry the
    # router's prefix and dependencies only in their effective context.
    for route in iter_route_contexts(app.routes):
        if not isinstance(route.original_route, APIRoute) or not (route.path or "").startswith(PREFIX):
            continue
        calls = set(_calls(route.dependant))
        for method in sorted(route.methods or ()):
            where = f"{method} {route.path}"
            if request_identity not in calls or rate_limit not in calls:
                problems.append(f"{where}: not built with api_router (identity and rate limits)")
            if (
                method == "POST"
                and idempotency not in calls
                and not any(hasattr(call, "not_idempotent_reason") for call in calls)
            ):
                problems.append(f"{where}: declares neither idempotency nor not_idempotent(reason)")
            model = route.response_model
            if method == "GET" and _is_list(model):
                problems.append(f"{where}: lists without CursorPage")
            if method == "GET" and isinstance(model, type) and issubclass(model, CursorPage):
                if not any(param.name in ("limit", "cursor") for param in _query_params(route.dependant)):
                    problems.append(f"{where}: a CursorPage without page_params")
    return problems


def _query_params(dependant: Dependant) -> Iterator[Any]:
    yield from dependant.query_params
    for sub in dependant.dependencies:
        yield from _query_params(sub)
