"""HTTP routes of the notifications module (issue #115): the caller's own notices, and where they want them."""

from __future__ import annotations

from datetime import datetime
from typing import Annotated
from uuid import UUID

from fastapi import Depends, Query
from fastapi.responses import Response
from pydantic import BaseModel, ConfigDict, Field, field_validator

from horizon.core.auditing import not_audited
from horizon.core.http.contract import raises
from horizon.core.http.conventions import api_router
from horizon.core.http.errors import Forbidden
from horizon.core.http.idempotency import not_idempotent
from horizon.core.http.identity import Identity
from horizon.core.http.pagination import CursorPage, PageParams, page_params
from horizon.core.http.permissions import no_permission_needed
from horizon.core.http.resources import Database
from horizon.modules.notifications.application import notices
from horizon.modules.notifications.domain.errors import NotificationNotFound
from horizon.modules.notifications.domain.notices import ALWAYS_TOLD, Channels, NoticeKind

router = api_router(tags=["notifications"])

OWN = Depends(no_permission_needed("it reads or changes only the caller's own notifications, whatever their roles"))


@raises(Forbidden)
async def _user_id(identity: Identity) -> str:
    """The caller's user id. An API key is told nothing: `403 forbidden`."""
    if identity.is_key:
        raise Forbidden("an API key has no notifications")
    return identity.user_id


UserId = Annotated[str, Depends(_user_id)]


class _Model(BaseModel):
    model_config = ConfigDict(extra="forbid")


class NotificationOut(_Model):
    id: UUID
    kind: NoticeKind = Field(description="What happened")
    run_id: UUID | None = Field(description="The forecast run it is about; null for the other kinds")
    plan_version_id: UUID | None = Field(
        description="The plan version that was commented on, or whose deadline it is; null for the other kinds, and "
        "for a deadline of a cycle that has no plan"
    )
    comment_id: UUID | None = Field(
        description="The comment, which may have been deleted since; null for the other kinds"
    )
    sop_cycle_id: UUID | None = Field(description="The S&OP cycle whose deadline it is; null for the other kinds")
    sop_stage: str | None = Field(description="The stage of the cycle; null without one")
    sop_task_id: UUID | None = Field(description="The task of the stage, when the deadline is a task's")
    calculation_id: UUID | None = Field(
        description="The purchase calculation with new urgent suggestions; null for the other kinds"
    )
    scope: str = Field(
        description="The scope of the run, the forecast schedule, the plan version or the S&OP cycle. For "
        "`sso_ending` and `scim_key_ending`, the last day (ISO 8601); for `support_requested` and `support_opened`, `support`; for "
        "`urgent_purchases`, `purchases`"
    )
    created_at: datetime
    read_at: datetime | None = Field(description="Null while it is unread")


class UnreadCountOut(_Model):
    unread: int


class Preference(_Model):
    kind: NoticeKind
    in_app: bool = Field(description="Listed in `GET /v1/notifications`")
    mail: bool = Field(description="Sent by e-mail")


class Preferences(_Model):
    preferences: list[Preference] = Field(min_length=1, max_length=len(NoticeKind) - len(ALWAYS_TOLD))

    @field_validator("preferences")
    @classmethod
    def _each_kind_once(cls, value: list[Preference]) -> list[Preference]:
        if len({one.kind for one in value}) != len(value):
            raise ValueError("name each kind once")
        if any(one.kind in ALWAYS_TOLD for one in value):
            raise ValueError("a notice of support access cannot be switched off")
        return value


def _preferences(channels: dict[NoticeKind, Channels]) -> Preferences:
    return Preferences(
        preferences=[Preference(kind=kind, in_app=one.in_app, mail=one.mail) for kind, one in channels.items()]
    )


@router.get("/notifications", dependencies=[OWN])
@raises()
async def list_notifications(
    identity: Identity,
    user_id: UserId,
    database: Database,
    page: Annotated[PageParams, Depends(page_params)],
    unread: Annotated[bool, Query(description="Only the unread ones")] = False,
) -> CursorPage[NotificationOut]:
    """The signed-in user's notifications in their active tenant, the newest first: the forecast runs they started or
    scheduled that finished or failed, a schedule of theirs whose forecast did not start for want of a free place,
    the comments on plans that mention or answer them and, for tenant admins, a certificate or client secret of
    the organization's sign-in or the key of its directory that ends, and the Horizon team's requests to see the tenant's data; and
    for supply planners, a purchase calculation with new urgent suggestions. Kept for 90 days."""
    found, cursor = await notices.list_notices(database, identity.tenant, user_id, page, unread=unread)
    return CursorPage(
        items=[
            NotificationOut(
                id=one.id,
                kind=one.kind,
                run_id=one.about.run_id,
                plan_version_id=one.about.plan_version_id,
                comment_id=one.about.comment_id,
                sop_cycle_id=one.about.sop_cycle_id,
                sop_stage=one.about.sop_stage,
                sop_task_id=one.about.sop_task_id,
                calculation_id=one.about.calculation_id,
                scope=one.scope,
                created_at=one.created_at,
                read_at=one.read_at,
            )
            for one in found
        ],
        next_cursor=cursor,
    )


@router.get("/notifications/unread-count", dependencies=[OWN])
@raises()
async def count_unread_notifications(identity: Identity, user_id: UserId, database: Database) -> UnreadCountOut:
    """How many of the signed-in user's notifications are unread."""
    return UnreadCountOut(unread=await notices.count_unread(database, identity.tenant, user_id))


@router.post(
    "/notifications/{notification_id}:read",
    status_code=204,
    response_class=Response,
    dependencies=[OWN, Depends(not_idempotent("reading it again changes nothing"))],
)
@not_audited("what the caller has read, which changes no business data")
@raises(NotificationNotFound)
async def read_notification(notification_id: UUID, identity: Identity, user_id: UserId, database: Database) -> Response:
    """Mark one of the signed-in user's notifications read."""
    await notices.mark_read(database, identity.tenant, user_id, notification_id)
    return Response(status_code=204)


@router.post(
    "/notifications:read-all",
    status_code=204,
    response_class=Response,
    dependencies=[OWN, Depends(not_idempotent("reading them again changes nothing"))],
)
@not_audited("what the caller has read, which changes no business data")
@raises()
async def read_all_notifications(identity: Identity, user_id: UserId, database: Database) -> Response:
    """Mark every notification of the signed-in user read."""
    await notices.mark_all_read(database, identity.tenant, user_id)
    return Response(status_code=204)


@router.get("/me/notification-preferences", dependencies=[OWN])
@raises()
async def read_my_notification_preferences(identity: Identity, user_id: UserId, database: Database) -> Preferences:
    """Where the signed-in user wants each kind of notification in their active tenant. Everywhere until they choose.
    Notices of support access have no preference: tenant admins always get them."""
    return _preferences(await notices.get_channels(database, identity.tenant, user_id))


@router.put("/me/notification-preferences", dependencies=[OWN])
@not_audited("a preference of the caller, which changes no business data")
@raises()
async def update_my_notification_preferences(
    body: Preferences, identity: Identity, user_id: UserId, database: Database
) -> Preferences:
    """Choose where the signed-in user wants each kind of notification. A kind left out stays as it is. It holds for
    what happens from now on."""
    chosen = {one.kind: Channels(one.in_app, one.mail) for one in body.preferences}
    return _preferences(await notices.set_channels(database, identity.tenant, user_id, chosen))
