"""The routes of transfer releases (issue #127, 06-inventory-optimization §6, 09-api-design §4): those of purchase
releases, for the transfers of a supply network. A release has one kind, so an ERP never reads a transfer as a purchase.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Annotated
from uuid import UUID

from fastapi import Depends, Request
from fastapi.responses import JSONResponse, Response
from pydantic import Field

from horizon.core.auditing import audited
from horizon.core.http.contract import raises
from horizon.core.http.conventions import api_router
from horizon.core.http.idempotency import IdempotentRequest, idempotency
from horizon.core.http.identity import Identity
from horizon.core.http.pagination import CursorPage, PageParams, page_params
from horizon.core.http.permissions import require_permission
from horizon.core.http.resources import Database
from horizon.core.permissions import Permission
from horizon.core.tenancy import TenantContext
from horizon.modules.audit.api import Caller
from horizon.modules.inventory.application import recommendations as service
from horizon.modules.inventory.domain.errors import (
    NothingToRelease,
    RecommendationChanged,
    RecommendationNotFound,
    ReleaseNotFound,
)
from horizon.modules.inventory.domain.recommendations import Kind, Recommendation, Seen
from horizon.modules.inventory.http.replenishment import (
    CHANGED,
    ReleaseIn,
    ReleaseLine,
    ReleaseMade,
    ReleaseOut,
    changed_problem,
)

READ = Depends(require_permission(Permission.DATA_READ))
MANAGE = Depends(require_permission(Permission.RECOMMENDATIONS_MANAGE))
Page = Annotated[PageParams, Depends(page_params)]

router = api_router(tags=["inventory"])


class TransferLine(ReleaseLine):
    """A transfer for the ERP. `suggestion_id` never comes twice, in any release."""

    source_location_code: str = Field(description="The location it leaves; `location_code` is where it goes")

    @classmethod
    def of(cls, one: Recommendation) -> TransferLine:
        line = ReleaseLine.of(one)
        return cls(**line.model_dump(), source_location_code=one.source_location_code or "")


@router.post("/transfer-releases", status_code=201, response_model=ReleaseMade, dependencies=[MANAGE])
@audited("transfer_release.created")
@raises(NothingToRelease, RecommendationNotFound, RecommendationChanged, adds=CHANGED)
async def create_transfer_release(
    body: ReleaseIn,
    request: Request,
    identity: Identity,
    actor: Caller,
    idempotent: Annotated[IdempotentRequest, Depends(idempotency)],
    database: Database,
) -> Response:
    """Hand accepted transfers over to the ERP, for good, as `POST /v1/purchase-releases` does with purchases. Send an
    `Idempotency-Key`: a repeated request then gets the same release. A refusal names what changed, as for
    `POST /v1/recommendations:accept`."""
    chosen = None
    if body.recommendations is not None:
        chosen = [Seen(one.id, one.revision) for one in body.recommendations]
    try:
        async with database.transaction(identity.tenant) as connection:

            async def create() -> Response:
                made, left = await service.release_in(
                    connection, identity.tenant, chosen, actor=actor, kind=Kind.TRANSFER
                )
                out = ReleaseMade(**ReleaseOut.of(made).model_dump(), left=left)
                location = {"Location": f"/v1/transfer-releases/{made.id}"}
                return JSONResponse(out.model_dump(mode="json"), 201, location)

            return await idempotent.respond(connection, create)
    except RecommendationChanged as refused:
        return changed_problem(refused, request)


@router.get("/transfer-releases", dependencies=[READ])
@raises()
async def list_transfer_releases(identity: Identity, database: Database, page: Page) -> CursorPage[ReleaseOut]:
    """The newest first."""
    found, cursor = await service.list_releases(database, identity.tenant, page, kind=Kind.TRANSFER)
    return CursorPage(items=[ReleaseOut.of(one) for one in found], next_cursor=cursor)


@router.get("/transfer-releases/{release_id}", dependencies=[READ])
@raises(ReleaseNotFound)
async def read_transfer_release(release_id: UUID, identity: Identity, database: Database) -> ReleaseOut:
    return ReleaseOut.of(await service.get_release(database, identity.tenant, release_id, kind=Kind.TRANSFER))


@router.get("/transfer-releases/{release_id}/lines", dependencies=[READ])
@raises(ReleaseNotFound)
async def list_transfer_release_lines(
    release_id: UUID, identity: Identity, database: Database, page: Page
) -> CursorPage[TransferLine]:
    """What to move, by item and location. They never change."""
    found, cursor = await service.list_lines(database, identity.tenant, release_id, page, kind=Kind.TRANSFER)
    return CursorPage(items=[TransferLine.of(one) for one in found], next_cursor=cursor)


@raises(ReleaseNotFound)
def exported_transfer_release(database: Database) -> Callable[[TenantContext, UUID], Awaitable[None]]:
    """Whether the tenant has a release of transfers, for the forecasting module's route, which has the exports."""

    async def find(context: TenantContext, release_id: UUID) -> None:
        await service.get_release(database, context, release_id, kind=Kind.TRANSFER)

    return find
