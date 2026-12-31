"""What SCIM changes in HTTP (RFC 7644 §3.12, §8.1): its media type, and its shape of an error.

Every answer under `PREFIX` has them, whatever refused the request: the routes of `horizon.modules.tenancy.http.scim`,
the caller's identity, the rate limits or the body limit. A SCIM client reads no Problem Details."""

from __future__ import annotations

from collections.abc import Mapping

from fastapi.responses import JSONResponse

PREFIX = "/v1/scim/v2"
SCIM_JSON = "application/scim+json"
ERROR_SCHEMA = "urn:ietf:params:scim:api:messages:2.0:Error"
# Parts of SCIM that Horizon does not have, by the segment of the path that names them (09-api-design §4).
_UNSUPPORTED = frozenset({"bulk", "me", ".search"})

MAX_GROUP_BODY = 2 * 1024 * 1024  # bytes: a request can name all of a group's 10,000 members


class ScimResponse(JSONResponse):
    media_type = SCIM_JSON


def is_scim(path: str) -> bool:
    return path == PREFIX or path.startswith(PREFIX + "/")


def body_limit_of(path: str, otherwise: int) -> int:
    """The most bytes that a request to this path sends."""
    groups = f"{PREFIX}/Groups"
    return MAX_GROUP_BODY if path == groups or path.startswith(f"{groups}/") else otherwise


def is_unsupported(path: str) -> bool:
    """Whether the path names a part of SCIM that Horizon does not have, rather than nothing at all."""
    return is_scim(path) and not _UNSUPPORTED.isdisjoint(path.removeprefix(PREFIX).lower().split("/"))


def scim_error(
    status: int, detail: str, *, scim_type: str | None = None, headers: Mapping[str, str] | None = None
) -> ScimResponse:
    body = {"schemas": [ERROR_SCHEMA], "status": str(status), "detail": detail}
    if scim_type is not None:
        body["scimType"] = scim_type
    return ScimResponse(body, status_code=status, headers=dict(headers or {}))
