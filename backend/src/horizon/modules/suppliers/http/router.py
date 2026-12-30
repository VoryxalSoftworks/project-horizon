"""The customer's routes of suppliers, the people who read for them and what is shared (issue #145, 09-api-design §4).
Keep handlers thin.

A tenant admin (`suppliers.manage`) says who the suppliers are and lets people in. A supply planner
(`supplier_shares.manage`) says what they get. An API key can be given neither. Any role reads suppliers and shares;
only who lets people in sees their addresses."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Annotated
from uuid import UUID

from fastapi import Depends, Query
from fastapi.responses import JSONResponse, Response
from pydantic import AfterValidator, BaseModel, ConfigDict, Field

from horizon.core.auditing import audited
from horizon.core.http.contract import raises
from horizon.core.http.conventions import api_router
from horizon.core.http.idempotency import IdempotentRequest, idempotency, not_idempotent
from horizon.core.http.identity import Identity
from horizon.core.http.pagination import CursorPage, PageParams, page_params
from horizon.core.http.permissions import require_permission
from horizon.core.http.preconditions import IfMatch, quoted
from horizon.core.http.rate_limits import cost
from horizon.core.http.resources import Database
from horizon.core.permissions import Permission
from horizon.modules.audit.api import Caller
from horizon.modules.suppliers.application import shares, suppliers
from horizon.modules.suppliers.domain.errors import (
    InvalidSupplierShare,
    SupplierAddressNotPossible,
    SupplierCodeTaken,
    SupplierLimitReached,
    SupplierNotFound,
    SupplierPersonExists,
    SupplierPersonNotFound,
    SupplierShareNotFound,
)
from horizon.modules.suppliers.domain.suppliers import (
    MAX_ITEMS,
    MAX_LOCATIONS,
    MAX_PERIODS,
    Locale,
    Person,
    PersonState,
    Share,
    ShareItem,
    ShareTerms,
    Supplier,
)
from horizon.modules.tenancy.api import is_company_address, normal_email

router = api_router(tags=["suppliers"])

READ = Depends(require_permission(Permission.DATA_READ))
LET_IN = Depends(require_permission(Permission.SUPPLIERS_MANAGE))
SHARE = Depends(require_permission(Permission.SUPPLIER_SHARES_MANAGE))
ONCE = Depends(not_idempotent("each step is taken once: a repeated one answers 404"))
AGAIN = Depends(not_idempotent("a repeated one renews from now on, which is what it asks for"))
ETAG = {"ETag": {"description": "The version, for If-Match (09-api-design §3.5)", "schema": {"type": "string"}}}
Page = Annotated[PageParams, Depends(page_params)]
Idempotent = Annotated[IdempotentRequest, Depends(idempotency)]


def _printable(value: str) -> str:
    """One line of text, without the space around it."""
    value = value.strip()
    if not value or not value.isprintable():
        raise ValueError("one line of text")
    return value


Code = Annotated[str, Field(min_length=1, max_length=64), AfterValidator(_printable)]
Name = Annotated[str, Field(min_length=1, max_length=200), AfterValidator(_printable)]


class Model(BaseModel):
    model_config = ConfigDict(extra="forbid")


class SupplierIn(Model):
    code: Code = Field(description="Your code of the supplier; one supplier in use has it")
    name: Name


class SupplierOut(Model):
    id: UUID
    code: str
    name: str
    created_at: datetime
    ended_at: datetime | None = Field(description="Null while it is in use")
    people: int = Field(description="How many have access or an invitation")
    shares: int = Field(description="How many shares are in use")

    @classmethod
    def of(cls, one: Supplier) -> SupplierOut:
        return cls(
            id=one.id,
            code=one.code,
            name=one.name,
            created_at=one.created_at,
            ended_at=one.ended_at,
            people=one.people,
            shares=one.shares,
        )


class SupplierPersonIn(Model):
    email: Annotated[str, Field(min_length=3, max_length=254), AfterValidator(normal_email)]
    locale: Locale = Field(default="pt-BR", description="The language of the invitation's mail")


class SupplierPersonOut(Model):
    id: UUID
    email: str | None = Field(description="Null once the access has ended and nothing is left to do")
    state: PersonState = Field(description="`failed`: nobody could be invited at the address")
    invited_at: datetime
    accepted_at: datetime | None
    ends_at: datetime = Field(description="When it ends by itself: the invitation, or a year after it or its renewal")
    ended_at: datetime | None

    @classmethod
    def of(cls, one: Person) -> SupplierPersonOut:
        return cls(
            id=one.id,
            email=one.email,
            state=one.state(datetime.now(UTC)),
            invited_at=one.invited_at,
            accepted_at=one.accepted_at,
            ends_at=one.until,
            ended_at=one.ended_at,
        )


class SupplierShareItemModel(Model):
    item_code: Code
    own_code: Code | None = Field(default=None, description="The supplier's own code of the item, shown beside yours")


class SupplierShareIn(Model):
    name: Name = Field(description="The supplier sees it")
    scope: str = Field(default="default", min_length=1, max_length=64, description="The scope of the plan it takes")
    items: list[SupplierShareItemModel] = Field(min_length=1, max_length=MAX_ITEMS)
    locations: list[Code] | None = Field(
        default=None, min_length=1, max_length=MAX_LOCATIONS, description="Whose demand counts; null for all of them"
    )
    by_location: bool = Field(
        default=False,
        description="Whether the supplier sees the demand of each location, which `locations` then has to name. "
        "Otherwise it sees them added up, and not how many there are",
    )
    periods: int = Field(ge=1, le=MAX_PERIODS, description="How many of the plan's first periods")

    def terms(self) -> ShareTerms:
        return ShareTerms(
            name=self.name,
            scope=self.scope,
            by_location=self.by_location,
            locations=None if self.locations is None else tuple(self.locations),
            periods=self.periods,
            items=tuple(ShareItem(item.item_code, item.own_code) for item in self.items),
        )


class NewSupplierShareIn(SupplierShareIn):
    supplier_id: UUID


class SupplierShareOut(Model):
    id: UUID
    supplier_id: UUID
    name: str
    scope: str
    locations: list[str] | None
    by_location: bool
    periods: int
    revision: int = Field(description="Grows with each change: a copy says which one it was made of")
    lines: int = Field(description="The most lines that a copy of it has")
    created_at: datetime
    changed_at: datetime | None
    ended_at: datetime | None

    @classmethod
    def of(cls, one: Share) -> SupplierShareOut:
        return cls(**_share_values(one))


class SupplierShareDetailOut(SupplierShareOut):
    items: list[SupplierShareItemModel]


def _share_values(one: Share) -> dict[str, object]:
    values = {name: getattr(one, name) for name in SupplierShareOut.model_fields}
    return {**values, "locations": None if one.locations is None else list(one.locations)}


# ---- suppliers -------------------------------------------------------------------------------------------- #


@router.get("/suppliers", dependencies=[READ])
@raises()
async def list_suppliers(
    identity: Identity,
    database: Database,
    page: Page,
    ended: Annotated[bool, Query(description="Those that have ended, instead of those in use")] = False,
) -> CursorPage[SupplierOut]:
    """By code."""
    found, cursor = await suppliers.list_suppliers(database, identity.tenant, page, ended=ended)
    return CursorPage(items=[SupplierOut.of(one) for one in found], next_cursor=cursor)


@router.get("/suppliers/{supplier_id}", dependencies=[READ])
@raises(SupplierNotFound)
async def read_supplier(supplier_id: UUID, identity: Identity, database: Database) -> SupplierOut:
    return SupplierOut.of(await suppliers.get_supplier(database, identity.tenant, supplier_id))


@router.post("/suppliers", status_code=201, response_model=SupplierOut, dependencies=[LET_IN])
@audited("supplier.created")
@raises(SupplierCodeTaken, SupplierLimitReached)
async def create_supplier(
    body: SupplierIn, identity: Identity, actor: Caller, idempotent: Idempotent, database: Database
) -> Response:
    """At most 500 in use."""
    async with database.transaction(identity.tenant) as connection:

        async def create() -> Response:
            made = await suppliers.create_supplier_in(connection, identity.tenant, body.code, body.name, actor=actor)
            headers = {"Location": f"/v1/suppliers/{made.id}"}
            return JSONResponse(SupplierOut.of(made).model_dump(mode="json"), 201, headers)

        return await idempotent.respond(connection, create)


@router.put("/suppliers/{supplier_id}", dependencies=[LET_IN])
@audited("supplier.changed")
@raises(SupplierNotFound, SupplierCodeTaken)
async def change_supplier(
    supplier_id: UUID, body: SupplierIn, identity: Identity, actor: Caller, database: Database
) -> SupplierOut:
    """Another code or name. The supplier's people see the name."""
    changed = await suppliers.change_supplier(database, identity.tenant, supplier_id, body.code, body.name, actor=actor)
    return SupplierOut.of(changed)


@router.post("/suppliers/{supplier_id}:end", status_code=204, response_class=Response, dependencies=[LET_IN, ONCE])
@audited("supplier.ended")
@raises(SupplierNotFound)
async def end_supplier(supplier_id: UUID, identity: Identity, actor: Caller, database: Database) -> Response:
    """End the supplier for good: its people lose their access at once, and what was sent to it is withdrawn."""
    await suppliers.end_supplier(database, identity.tenant, supplier_id, actor=actor)
    return Response(status_code=204)


# ---- people ----------------------------------------------------------------------------------------------- #


@router.get("/suppliers/{supplier_id}/people", dependencies=[LET_IN])
@raises(SupplierNotFound)
async def list_supplier_people(
    supplier_id: UUID, identity: Identity, database: Database, page: Page
) -> CursorPage[SupplierPersonOut]:
    """The newest first, those whose access has ended included."""
    found, cursor = await suppliers.list_people(database, identity.tenant, supplier_id, page)
    return CursorPage(items=[SupplierPersonOut.of(one) for one in found], next_cursor=cursor)


@router.post(
    "/suppliers/{supplier_id}/people",
    status_code=202,
    response_model=SupplierPersonOut,
    dependencies=[LET_IN],
    openapi_extra=cost(20),  # each one sends a mail
)
@audited("supplier_person.invited")
@raises(SupplierNotFound, SupplierAddressNotPossible, SupplierPersonExists, SupplierLimitReached)
async def invite_supplier_person(
    supplier_id: UUID,
    body: SupplierPersonIn,
    identity: Identity,
    actor: Caller,
    idempotent: Idempotent,
    database: Database,
) -> Response:
    """Let somebody of the supplier read what is sent to it, in the supplier portal and nowhere else. They get a mail
    whose link works for 3 days, and have access until a year after the invitation, once they accept. At most 20 people a supplier. An address
    of your own company is refused: its people are members."""
    async with database.transaction(identity.tenant) as connection:

        async def invite() -> Response:
            person = await suppliers.invite_in(
                connection,
                identity.tenant,
                supplier_id,
                body.email,
                body.locale,
                of_the_company=is_company_address,
                actor=actor,
            )
            return JSONResponse(SupplierPersonOut.of(person).model_dump(mode="json"), 202)

        return await idempotent.respond(connection, invite)


@router.post("/suppliers/{supplier_id}/people/{person_id}:renew", dependencies=[LET_IN, AGAIN])
@audited("supplier_person.renewed")
@raises(SupplierPersonNotFound)
async def renew_supplier_person(
    supplier_id: UUID, person_id: UUID, identity: Identity, actor: Caller, database: Database
) -> SupplierPersonOut:
    """A year of access from now on, for somebody who has it."""
    return SupplierPersonOut.of(await suppliers.renew(database, identity.tenant, supplier_id, person_id, actor=actor))


@router.post(
    "/suppliers/{supplier_id}/people/{person_id}:end",
    status_code=204,
    response_class=Response,
    dependencies=[LET_IN, ONCE],
)
@audited("supplier_person.ended")
@raises(SupplierPersonNotFound)
async def end_supplier_person(
    supplier_id: UUID, person_id: UUID, identity: Identity, actor: Caller, database: Database
) -> Response:
    """End the access, or the invitation, at once."""
    await suppliers.end_person(database, identity.tenant, supplier_id, person_id, actor=actor)
    return Response(status_code=204)


# ---- shares ----------------------------------------------------------------------------------------------- #


@router.get("/supplier-shares", dependencies=[READ])
@raises()
async def list_supplier_shares(
    identity: Identity, database: Database, page: Page, supplier_id: UUID | None = None
) -> CursorPage[SupplierShareOut]:
    """Those in use, the newest first, without their items."""
    found, cursor = await shares.list_shares(database, identity.tenant, page, supplier_id)
    return CursorPage(items=[SupplierShareOut.of(one) for one in found], next_cursor=cursor)


@router.get("/supplier-shares/{share_id}", dependencies=[READ], responses={200: {"headers": ETAG}})
@raises(SupplierShareNotFound)
async def read_supplier_share(
    share_id: UUID, identity: Identity, database: Database, response: Response
) -> SupplierShareDetailOut:
    share, items = await shares.get_share(database, identity.tenant, share_id)
    response.headers["ETag"] = quoted(share.tag)
    listed = [SupplierShareItemModel(item_code=item.item_code, own_code=item.own_code) for item in items]
    return SupplierShareDetailOut(**_share_values(share), items=listed)


@router.post("/supplier-shares", status_code=201, response_model=SupplierShareOut, dependencies=[SHARE])
@audited("supplier_share.created")
@raises(InvalidSupplierShare, SupplierNotFound, SupplierLimitReached)
async def create_supplier_share(
    body: NewSupplierShareIn, identity: Identity, actor: Caller, idempotent: Idempotent, database: Database
) -> Response:
    """Say what a supplier gets. Nothing is sent by this: prepare a copy, look at it and send it. At most 5 shares a
    supplier, 5,000 lines a share and 100,000 of all shares together."""
    async with database.transaction(identity.tenant) as connection:

        async def create() -> Response:
            made = await shares.create_share_in(
                connection, identity.tenant, body.supplier_id, body.terms(), actor=actor
            )
            headers = {"Location": f"/v1/supplier-shares/{made.id}"}
            return JSONResponse(SupplierShareOut.of(made).model_dump(mode="json"), 201, headers)

        return await idempotent.respond(connection, create)


@router.put("/supplier-shares/{share_id}", dependencies=[SHARE])
@audited("supplier_share.changed")
@raises(InvalidSupplierShare, SupplierShareNotFound, SupplierLimitReached)
async def replace_supplier_share(
    share_id: UUID, body: SupplierShareIn, identity: Identity, actor: Caller, database: Database, expected: IfMatch
) -> SupplierShareOut:
    """Say anew what the supplier gets. What it reads now stays until another copy is sent."""
    changed = await shares.replace_share(
        database, identity.tenant, share_id, body.terms(), expected=expected, actor=actor
    )
    return SupplierShareOut.of(changed)


@router.post("/supplier-shares/{share_id}:end", status_code=204, response_class=Response, dependencies=[SHARE, ONCE])
@audited("supplier_share.ended")
@raises(SupplierShareNotFound)
async def end_supplier_share(share_id: UUID, identity: Identity, actor: Caller, database: Database) -> Response:
    """End the share, and withdraw what was sent of it."""
    await shares.end_share(database, identity.tenant, share_id, actor=actor)
    return Response(status_code=204)
