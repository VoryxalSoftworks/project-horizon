"""The routes of the copies that suppliers read (issue #145): prepared by the worker, looked at and sent by a supply
planner. They need the planning module's `last_published_plan`, which the entrypoint passes in."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from datetime import date, datetime
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Query
from fastapi.responses import JSONResponse, Response
from pydantic import Field

from horizon.core.auditing import audited
from horizon.core.http.contract import raises
from horizon.core.http.conventions import api_router
from horizon.core.http.idempotency import not_idempotent
from horizon.core.http.identity import Identity
from horizon.core.http.pagination import CursorPage
from horizon.core.http.rate_limits import cost
from horizon.core.http.resources import Database
from horizon.core.tenancy import TenantContext
from horizon.modules.audit.api import Caller
from horizon.modules.planning.api import LastPublished
from horizon.modules.suppliers.application import shares as service
from horizon.modules.suppliers.domain.errors import (
    SupplierCopyNotFound,
    SupplierCopyOutdated,
    SupplierCopyWrongState,
    SupplierPlanNotFound,
    SupplierShareNotFound,
)
from horizon.modules.suppliers.domain.suppliers import MAX_AT_ONCE, Copy, CopyLine, CopyStatus, PublishedPlan
from horizon.modules.suppliers.http.router import ONCE, READ, SHARE, Idempotent, Model, Page

SENT_ONCE = Depends(not_idempotent("a copy is sent once: a repeated request answers 409"))
FindLastPublished = Callable[[TenantContext, str], Awaitable[LastPublished | None]]
Chosen = Annotated[list[UUID], Field(min_length=1, max_length=MAX_AT_ONCE)]


class SupplierCopiesIn(Model):
    share_ids: Chosen


class AskedSupplierCopyOut(Model):
    id: UUID
    share_id: UUID


class AskedSupplierCopiesOut(Model):
    copies: list[AskedSupplierCopyOut]


class SupplierSendIn(Model):
    copy_ids: Chosen


class SupplierCopyOut(Model):
    id: UUID
    share_id: UUID
    supplier_id: UUID
    share_revision: int
    name: str
    by_location: bool
    plan_version_id: UUID
    plan_published_at: datetime
    status: CopyStatus = Field(description="`ready`: waits for a planner to send it. `open`: the supplier reads it")
    error_code: str | None = Field(description="Why it failed: `supplier_copy_outdated` or `preparation_failed`")
    periods: list[date] | None = Field(description="The first day of each period")
    until: date | None = Field(description="The day after the last period")
    lines: int | None
    missing: list[str] | None = Field(description="Items of the share that the plan does not have")
    missing_locations: list[str] | None = Field(
        description="Locations of the share where the plan has none of its items: nothing of them is in the numbers"
    )
    requested_by: str
    requested_at: datetime
    sent_by: str | None
    sent_at: datetime | None
    closed_at: datetime | None = Field(description="When it failed, was replaced or was withdrawn")
    lines_deleted_at: datetime | None = Field(description="Its numbers go 90 days after it was closed")
    openings: int = Field(description="How many people of the supplier have opened it")
    first_opened_at: datetime | None

    @classmethod
    def of(cls, one: Copy) -> SupplierCopyOut:
        apart = {
            "periods": None if one.starts is None else list(one.starts[:-1]),
            "until": None if one.starts is None else one.starts[-1],
            "missing": None if one.missing is None else list(one.missing),
            "missing_locations": None if one.missing_locations is None else list(one.missing_locations),
        }
        return cls(**{name: getattr(one, name) for name in cls.model_fields if name not in apart}, **apart)


class SupplierCopiesOut(Model):
    copies: list[SupplierCopyOut]


class SupplierCopyLineOut(Model):
    place: int
    item_code: str
    own_code: str | None = Field(description="The supplier's own code")
    description: str | None
    unit: str | None
    location_code: str | None = Field(description="Null when the locations are added up")
    location_name: str | None
    quantities: list[float] = Field(description="One for each period, in the item's unit")

    @classmethod
    def of(cls, one: CopyLine) -> SupplierCopyLineOut:
        return cls(**{**{name: getattr(one, name) for name in cls.model_fields}, "quantities": list(one.quantities)})


def copies_router(last_published_plan: Callable[..., FindLastPublished]) -> APIRouter:
    """`last_published_plan` is the planning module's dependency."""
    router = api_router(tags=["suppliers"])

    def _plans(find: FindLastPublished = Depends(last_published_plan)) -> service.FindPlan:  # noqa: B008 - FastAPI's
        async def found(context: TenantContext, scope: str) -> PublishedPlan | None:
            plan = await find(context, scope)
            return None if plan is None else PublishedPlan(plan.version_id, plan.published_at, plan.edits_seq)

        return found

    @router.post(
        "/supplier-copies",
        status_code=202,
        response_model=AskedSupplierCopiesOut,
        dependencies=[SHARE],
        openapi_extra=cost(20),
    )
    @audited("supplier_copy.requested")
    @raises(SupplierShareNotFound, SupplierPlanNotFound, SupplierCopyOutdated)
    async def prepare_supplier_copies(
        body: SupplierCopiesIn,
        identity: Identity,
        actor: Caller,
        idempotent: Idempotent,
        database: Database,
        find_plan: service.FindPlan = Depends(_plans),  # noqa: B008 - an argument, so not in the annotation
    ) -> Response:
        """Copy the numbers of the plan that was published last, for up to 200 shares, in the background: within a
        minute or two each is `ready`. No supplier sees anything of it until it is sent. A copy that waited to be sent
        makes room for the new one of its share."""
        plans = await service.plans_of(database, identity.tenant, body.share_ids, find_plan)
        async with database.transaction(identity.tenant) as connection:

            async def prepare() -> Response:
                asked = await service.prepare_in(connection, identity.tenant, body.share_ids, plans, actor=actor)
                out = AskedSupplierCopiesOut(
                    copies=[AskedSupplierCopyOut(id=id_, share_id=share_id) for id_, share_id in asked]
                )
                return JSONResponse(out.model_dump(mode="json"), 202)

            return await idempotent.respond(connection, prepare)

    @router.get("/supplier-copies", dependencies=[READ])
    @raises(SupplierShareNotFound)
    async def list_supplier_copies(
        identity: Identity, database: Database, page: Page, share_id: Annotated[UUID, Query()]
    ) -> CursorPage[SupplierCopyOut]:
        """Of a share, the newest first."""
        found, cursor = await service.list_copies(database, identity.tenant, share_id, page)
        return CursorPage(items=[SupplierCopyOut.of(one) for one in found], next_cursor=cursor)

    @router.get("/supplier-copies/{copy_id}", dependencies=[READ])
    @raises(SupplierCopyNotFound)
    async def read_supplier_copy(copy_id: UUID, identity: Identity, database: Database) -> SupplierCopyOut:
        return SupplierCopyOut.of(await service.get_copy(database, identity.tenant, copy_id))

    @router.get("/supplier-copies/{copy_id}/lines", dependencies=[READ])
    @raises(SupplierCopyNotFound)
    async def list_supplier_copy_lines(
        copy_id: UUID, identity: Identity, database: Database, page: Page
    ) -> CursorPage[SupplierCopyLineOut]:
        """The numbers exactly as the supplier sees them. None once they were deleted."""
        found, cursor = await service.list_lines(database, identity.tenant, copy_id, page)
        return CursorPage(items=[SupplierCopyLineOut.of(one) for one in found], next_cursor=cursor)

    @router.post("/supplier-copies:send", dependencies=[SHARE, SENT_ONCE])
    @audited("supplier_copy.sent")
    @raises(SupplierCopyNotFound, SupplierCopyWrongState, SupplierCopyOutdated)
    async def send_supplier_copies(
        body: SupplierSendIn,
        identity: Identity,
        actor: Caller,
        database: Database,
        find_plan: service.FindPlan = Depends(_plans),  # noqa: B008 - an argument, so not in the annotation
    ) -> SupplierCopiesOut:
        """Let the suppliers read these copies, all or none. Each replaces what its supplier read of the share before.
        What somebody has read cannot be taken back. Refused for a copy of a plan or of a share that has changed."""
        sent = await service.send(database, identity.tenant, body.copy_ids, find_plan, actor=actor)
        return SupplierCopiesOut(copies=[SupplierCopyOut.of(one) for one in sent])

    @router.post("/supplier-copies/{copy_id}:withdraw", dependencies=[SHARE, ONCE])
    @audited("supplier_copy.withdrawn")
    @raises(SupplierCopyNotFound, SupplierCopyWrongState)
    async def withdraw_supplier_copy(
        copy_id: UUID, identity: Identity, actor: Caller, database: Database
    ) -> SupplierCopyOut:
        """Nobody of the supplier reads the copy from now on."""
        return SupplierCopyOut.of(await service.withdraw(database, identity.tenant, copy_id, actor=actor))

    return router
