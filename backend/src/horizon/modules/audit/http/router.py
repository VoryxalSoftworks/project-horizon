"""HTTP routes of the audit module, and the actor of a request for the routes that change something.

Only `tenant-admin` reads the log: an event can hold the IP address and browser of a person. The tenant comes
from the verified access token only.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Annotated, Literal
from uuid import UUID

from fastapi import Depends, Query, Request
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field

from horizon.core.auditing import ACTION
from horizon.core.http.contract import raises
from horizon.core.http.conventions import api_router
from horizon.core.http.data_scope import no_planning_data
from horizon.core.http.identity import Identity
from horizon.core.http.pagination import CursorPage, PageParams, page_params
from horizon.core.http.permissions import require_permission
from horizon.core.http.resources import Database
from horizon.core.permissions import Permission
from horizon.modules.audit.application.log import list_events
from horizon.modules.audit.domain.event import Actor, Event
from horizon.modules.audit.infrastructure.events_table import EventFilter

router = api_router(tags=["audit"], dependencies=[Depends(no_planning_data("what people did, with ids and counts"))])


async def request_actor(request: Request, identity: Identity) -> Actor:
    """The caller. The address is the connection's; behind a proxy, uvicorn replaces it with the one the proxy
    reports, and only for the proxies in `FORWARDED_ALLOW_IPS`, so a caller cannot choose it."""
    made = Actor.api_key if identity.is_key else Actor.user
    return made(
        identity.user_id,
        host=request.client.host if request.client is not None else None,
        user_agent=request.headers.get("user-agent"),
    )


Caller = Annotated[Actor, Depends(request_actor)]


class AuditEventOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    occurred_at: datetime
    actor_type: Literal["user", "system", "operator", "agent", "api_key", "platform_admin"]
    actor_id: str = Field(
        description="The id of the user (at the identity provider), workflow, agent, API key or person of the Horizon "
        "team (`platform_admin`), or the command"
    )
    action: str = Field(description="For example upload.requested")
    target_type: str
    target_id: str
    details: dict[str, str | int | None] = Field(description="Ids, versions and counts; never business values")
    request_id: str | None = Field(
        description="The X-Request-ID of the request. Of an event from before version 0.24.0, removed with the address"
    )
    trace_id: str | None
    ip: str | None = Field(description="Where the request came from. Removed 6 months after the event")
    user_agent: str | None = Field(description="The browser or client of the request. Removed 6 months after the event")
    address_cleared: bool = Field(description="Whether the event had an address or a browser that was removed")

    @classmethod
    def of(cls, event: Event) -> AuditEventOut:
        return cls.model_validate(event)


# PostgreSQL's text has no NUL, and its driver fails on times at the ends of Python's range.
Text = Annotated[str | None, Query(min_length=1, max_length=255, pattern=r"^[^\x00]+$")]
EARLIEST, LATEST = datetime(2000, 1, 1, tzinfo=UTC), datetime(2100, 1, 1, tzinfo=UTC)


@router.get("/audit-events", dependencies=[Depends(require_permission(Permission.AUDIT_READ))])
@raises()
async def read_audit_events(
    identity: Identity,
    database: Database,
    page: Annotated[PageParams, Depends(page_params)],
    since: Annotated[
        AwareDatetime | None, Query(alias="from", ge=EARLIEST, le=LATEST, description="From this time on")
    ] = None,
    until: Annotated[
        AwareDatetime | None, Query(alias="to", ge=EARLIEST, le=LATEST, description="Before this time")
    ] = None,
    action: Annotated[str | None, Query(max_length=100, pattern=f"^{ACTION.pattern}$")] = None,
    actor_id: Text = None,
    target_id: Text = None,
) -> CursorPage[AuditEventOut]:
    """What was changed in the tenant, by whom and from where, the newest first."""
    wanted = EventFilter(since=since, until=until, action=action, actor_id=actor_id, target_id=target_id)
    events, cursor = await list_events(database, identity.tenant, wanted, page)
    return CursorPage(items=[AuditEventOut.of(event) for event in events], next_cursor=cursor)
