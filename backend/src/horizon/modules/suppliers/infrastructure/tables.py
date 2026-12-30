"""The tables of the schema `suppliers` (migration 7b2e9f4c6a18) and what the product's own roles do with them. Every
function runs inside a tenant transaction. The database writes the times of an access and of a copy, and allows each
step once."""

from __future__ import annotations

from collections.abc import Collection, Mapping, Sequence
from datetime import datetime, timedelta
from typing import Any
from uuid import UUID

from sqlalchemy import (
    ARRAY,
    Boolean,
    Column,
    Date,
    DateTime,
    Float,
    Integer,
    MetaData,
    Row,
    Select,
    Table,
    Text,
    Uuid,
    case,
    delete,
    func,
    insert,
    or_,
    select,
    text,
    update,
)
from sqlalchemy.ext.asyncio import AsyncConnection

from horizon.core.http.pagination import PageParams, paginate, query_digest
from horizon.modules.suppliers.domain.suppliers import (
    LINES_KEPT,
    Copy,
    CopyLine,
    CopyStatus,
    Person,
    Share,
    ShareItem,
    ShareTerms,
    Step,
    Supplier,
)

metadata = MetaData(schema="suppliers")
_TIME = DateTime(timezone=True)


def _table(name: str, *columns: Column[Any]) -> Table:
    return Table(name, metadata, Column("tenant_id", Uuid, primary_key=True), *columns)


suppliers = _table(
    "suppliers",
    Column("id", Uuid, primary_key=True),
    Column("code", Text),
    Column("name", Text),
    Column("created_by", Text),
    Column("created_at", _TIME),
    Column("ended_by", Text),
    Column("ended_at", _TIME),
)
people = _table(
    "people",
    Column("id", Uuid, primary_key=True),
    Column("supplier_id", Uuid),
    Column("email", Text),
    Column("locale", Text),
    Column("person_id", Text),
    Column("invited_by", Text),
    Column("invited_at", _TIME),
    Column("answer_by", _TIME),
    Column("mailed_at", _TIME),
    Column("accepted_at", _TIME),
    Column("renewed_at", _TIME),
    Column("ends_at", _TIME),
    Column("ended_by", Text),
    Column("ended_at", _TIME),
    Column("error_code", Text),
    Column("tried_at", _TIME),
)
shares = _table(
    "shares",
    Column("id", Uuid, primary_key=True),
    Column("supplier_id", Uuid),
    Column("name", Text),
    Column("scope", Text),
    Column("by_location", Boolean),
    Column("locations", ARRAY(Text)),
    Column("periods", Integer),
    Column("revision", Integer),
    Column("lines", Integer),
    Column("created_by", Text),
    Column("created_at", _TIME),
    Column("changed_by", Text),
    Column("changed_at", _TIME),
    Column("ended_by", Text),
    Column("ended_at", _TIME),
)
share_items = _table(
    "share_items",
    Column("share_id", Uuid, primary_key=True),
    Column("item_code", Text, primary_key=True),
    Column("own_code", Text),
)
copies = _table(
    "copies",
    Column("id", Uuid, primary_key=True),
    Column("share_id", Uuid),
    Column("supplier_id", Uuid),
    Column("share_revision", Integer),
    Column("name", Text),
    Column("by_location", Boolean),
    Column("plan_version_id", Uuid),
    Column("plan_published_at", _TIME),
    Column("edits_seq", Integer),
    Column("status", Text),
    Column("error_code", Text),
    Column("starts", ARRAY(Date)),
    Column("lines", Integer),
    Column("missing", ARRAY(Text)),
    Column("missing_locations", ARRAY(Text)),
    Column("requested_by", Text),
    Column("requested_at", _TIME),
    Column("sent_by", Text),
    Column("sent_at", _TIME),
    Column("closed_by", Text),
    Column("closed_at", _TIME),
    Column("lines_deleted_at", _TIME),
    Column("tried_at", _TIME),
)
copy_lines = _table(
    "copy_lines",
    Column("copy_id", Uuid, primary_key=True),
    Column("place", Integer, primary_key=True),
    Column("item_code", Text),
    Column("own_code", Text),
    Column("description", Text),
    Column("unit", Text),
    Column("location_code", Text),
    Column("location_name", Text),
    Column("quantities", ARRAY(Float)),
)
copy_openings = _table(
    "copy_openings",
    Column("copy_id", Uuid, primary_key=True),
    Column("person", Uuid, primary_key=True),
    Column("opened_at", _TIME),
)
_COMING = (CopyStatus.PREPARING.value, CopyStatus.READY.value)
_NOW = func.clock_timestamp()


async def lock_suppliers(connection: AsyncConnection, tenant_id: UUID) -> None:
    """Changes to a tenant's suppliers, shares and copies are made one after the other, until this transaction ends: so
    a limit counts what is there, and an end meets nothing that was only just made."""
    key = f"suppliers:{tenant_id}"
    await connection.execute(text("SELECT pg_advisory_xact_lock(hashtextextended(:key, 0))"), {"key": key})


# ---- suppliers -------------------------------------------------------------------------------------------- #


def _suppliers() -> Select[Any]:
    going = select(func.count()).where(
        people.c.tenant_id == suppliers.c.tenant_id,
        people.c.supplier_id == suppliers.c.id,
        people.c.ended_at.is_(None),
    )
    shared = select(func.count()).where(
        shares.c.tenant_id == suppliers.c.tenant_id,
        shares.c.supplier_id == suppliers.c.id,
        shares.c.ended_at.is_(None),
    )
    return select(
        *(suppliers.c[name] for name in ("id", "code", "name", "created_at", "ended_at")),
        going.scalar_subquery().label("people"),
        shared.scalar_subquery().label("shares"),
    )


async def get_supplier(connection: AsyncConnection, supplier_id: UUID) -> Supplier | None:
    row = (await connection.execute(_suppliers().where(suppliers.c.id == supplier_id))).one_or_none()
    return None if row is None else Supplier(**row._mapping)


async def list_suppliers(
    connection: AsyncConnection, page: PageParams, *, ended: bool
) -> tuple[list[Supplier], str | None]:
    """Those in use by code, or the ended ones."""
    query = _suppliers().where(suppliers.c.ended_at.is_not(None) if ended else suppliers.c.ended_at.is_(None))
    query_id = query_digest("suppliers", str(ended))
    rows, cursor = await paginate(connection, query, [suppliers.c.code, suppliers.c.id], page, query_id=query_id)
    return [Supplier(**row._mapping) for row in rows], cursor


async def count_suppliers(connection: AsyncConnection) -> int:
    query = select(func.count()).select_from(suppliers).where(suppliers.c.ended_at.is_(None))
    return int((await connection.execute(query)).scalar_one())


async def code_taken(connection: AsyncConnection, code: str, *, but: UUID | None = None) -> bool:
    query = select(suppliers.c.id).where(func.lower(suppliers.c.code) == code.lower(), suppliers.c.ended_at.is_(None))
    if but is not None:
        query = query.where(suppliers.c.id != but)
    return (await connection.execute(query)).first() is not None


async def insert_supplier(
    connection: AsyncConnection, tenant_id: UUID, supplier_id: UUID, code: str, name: str, by: str
) -> None:
    values = {"tenant_id": tenant_id, "id": supplier_id, "code": code, "name": name, "created_by": by}
    await connection.execute(insert(suppliers).values(values))


async def rename_supplier(connection: AsyncConnection, supplier_id: UUID, code: str, name: str) -> None:
    await connection.execute(update(suppliers).where(suppliers.c.id == supplier_id).values(code=code, name=name))


async def end_supplier(connection: AsyncConnection, supplier_id: UUID, by: str) -> None:
    """The supplier, its people, its shares and its copies: nobody of it reads anything from the commit on."""
    ended = {"ended_by": by, "ended_at": _NOW}
    await connection.execute(update(suppliers).where(suppliers.c.id == supplier_id).values(ended))
    for table in (people, shares):
        await connection.execute(
            update(table).where(table.c.supplier_id == supplier_id, table.c.ended_at.is_(None)).values(ended)
        )
    await _close(connection, copies.c.supplier_id == supplier_id, CopyStatus.WITHDRAWN, by)


# ---- people ----------------------------------------------------------------------------------------------- #

_PERSON = tuple(Person.__dataclass_fields__)


def _people() -> Select[Any]:
    return select(*(people.c[name] for name in _PERSON))


async def get_person(connection: AsyncConnection, id_: UUID) -> Person | None:
    row = (await connection.execute(_people().where(people.c.id == id_))).one_or_none()
    return None if row is None else Person(**row._mapping)


async def list_people(
    connection: AsyncConnection, supplier_id: UUID, page: PageParams
) -> tuple[list[Person], str | None]:
    """The newest first, ended ones included."""
    query = _people().where(people.c.supplier_id == supplier_id)
    query_id = query_digest("suppliers.people", str(supplier_id))
    rows, cursor = await paginate(connection, query, [people.c.id], page, query_id=query_id, descending=True)
    return [Person(**row._mapping) for row in rows], cursor


async def going_person_of(connection: AsyncConnection, email: str) -> Person | None:
    """The access of the address that nobody ended, its time over or not."""
    query = _people().where(people.c.email == email, people.c.ended_at.is_(None))
    row = (await connection.execute(query)).one_or_none()
    return None if row is None else Person(**row._mapping)


async def count_people(connection: AsyncConnection, supplier_id: UUID) -> int:
    query = (
        select(func.count()).select_from(people).where(people.c.supplier_id == supplier_id, people.c.ended_at.is_(None))
    )
    return int((await connection.execute(query)).scalar_one())


async def insert_person(
    connection: AsyncConnection, tenant_id: UUID, id_: UUID, supplier_id: UUID, email: str, locale: str, by: str
) -> None:
    values = {"tenant_id": tenant_id, "id": id_, "supplier_id": supplier_id, "email": email, "locale": locale}
    await connection.execute(insert(people).values(**values, invited_by=by))


async def end_person(connection: AsyncConnection, id_: UUID, by: str | None) -> bool:
    """End the access now; `by` None: its time was over. Whether this ended it."""
    values: dict[str, object] = {"ended_at": _NOW}
    if by is not None:
        values["ended_by"] = by
    done = await connection.execute(
        update(people).where(people.c.id == id_, people.c.ended_at.is_(None)).values(values)
    )
    return done.rowcount == 1


async def renew_person(connection: AsyncConnection, id_: UUID) -> None:
    """A year from now on. The database writes the days."""
    await connection.execute(update(people).where(people.c.id == id_).values(renewed_at=_NOW))


RETRY = timedelta(minutes=5)  # after a step that did not work
_GOING, _ENDED = people.c.ended_at.is_(None), people.c.ended_at.is_not(None)
_LAPSED = or_(
    (people.c.accepted_at.is_not(None)) & (people.c.ends_at <= _NOW),
    (people.c.accepted_at.is_(None)) & (people.c.answer_by <= _NOW),
)
# What the identity worker has to do for a person, by the database's clock and nobody else's.
_STEP = case(
    (_ENDED, Step.FORGET.value),
    (_LAPSED, Step.END.value),
    (people.c.person_id.is_(None), Step.FIND_ACCOUNT.value),
    else_=Step.MAIL.value,
)
_UNDONE = or_(_GOING & people.c.mailed_at.is_(None), _GOING & _LAPSED, _ENDED & people.c.email.is_not(None))


async def next_step(connection: AsyncConnection) -> tuple[UUID, Step] | None:
    """The next person with something to do. One whose step did not work waits for `RETRY`, and holds up nobody."""
    rested = or_(people.c.tried_at.is_(None), people.c.tried_at <= _NOW - RETRY)
    query = select(people.c.id, _STEP).where(_UNDONE, rested)
    row = (
        await connection.execute(query.order_by(people.c.tried_at.asc().nulls_first(), people.c.id).limit(1))
    ).first()
    return None if row is None else (row[0], Step(row[1]))


async def next_retry(connection: AsyncConnection) -> datetime | None:
    """When the next step that did not work is tried again."""
    found: datetime | None = (await connection.execute(select(func.min(people.c.tried_at)).where(_UNDONE))).scalar()
    return None if found is None else found + RETRY


async def put_off(connection: AsyncConnection, id_: UUID) -> None:
    await connection.execute(update(people).where(people.c.id == id_).values(tried_at=_NOW))


async def next_end(connection: AsyncConnection) -> datetime | None:
    """When the next access ends by itself."""
    until = case((people.c.accepted_at.is_(None), people.c.answer_by), else_=people.c.ends_at)
    query = select(func.min(until)).where(people.c.ended_at.is_(None))
    found: datetime | None = (await connection.execute(query)).scalar()
    return found


async def has_access(connection: AsyncConnection, person_id: str) -> bool:
    """Whether the account has an access of this tenant that goes on."""
    query = select(people.c.id).where(people.c.person_id == person_id, people.c.ended_at.is_(None))
    return (await connection.execute(query)).first() is not None


async def give_account(connection: AsyncConnection, id_: UUID, person_id: str) -> bool:
    """The access is of this account from now on. False: it ended, or got one meanwhile."""
    going = (people.c.id == id_, people.c.person_id.is_(None), people.c.ended_at.is_(None))
    return (await connection.execute(update(people).where(*going).values(person_id=person_id))).rowcount == 1


async def mark_mailed(connection: AsyncConnection, id_: UUID) -> None:
    going = (people.c.id == id_, people.c.ended_at.is_(None))
    await connection.execute(update(people).where(*going).values(mailed_at=_NOW))


async def fail_person(connection: AsyncConnection, id_: UUID, error_code: str) -> None:
    """Nobody can be invited at the address: the invitation ends."""
    going = (people.c.id == id_, people.c.ended_at.is_(None))
    await connection.execute(update(people).where(*going).values(ended_at=_NOW, error_code=error_code))


async def people_left(connection: AsyncConnection) -> list[tuple[UUID, str | None, str | None]]:
    """The id, account and address of each access that goes on, or whose end is still to be seen to."""
    query = select(people.c.id, people.c.person_id, people.c.email).where(or_(_GOING, people.c.email.is_not(None)))
    return [(row[0], row[1], row[2]) for row in await connection.execute(query.order_by(people.c.id))]


async def forget_address(connection: AsyncConnection, id_: UUID) -> None:
    await connection.execute(update(people).where(people.c.id == id_).values(email=None))


async def has_customers(connection: AsyncConnection, person_id: str) -> bool:
    """Whether any tenant has let the account in. It never says which."""
    query = text("SELECT suppliers.has_customers(:person)")
    return bool((await connection.execute(query, {"person": person_id})).scalar_one())


# ---- shares ----------------------------------------------------------------------------------------------- #

_SHARE = tuple(Share.__dataclass_fields__)


def _share(row: Row[Any]) -> Share:
    values = dict(zip(_SHARE, row, strict=True))
    values["locations"] = None if values["locations"] is None else tuple(values["locations"])
    return Share(**values)


async def get_share(connection: AsyncConnection, share_id: UUID) -> Share | None:
    query = select(*(shares.c[name] for name in _SHARE)).where(shares.c.id == share_id)
    row = (await connection.execute(query)).one_or_none()
    return None if row is None else _share(row)


async def shares_of(connection: AsyncConnection, share_ids: Collection[UUID]) -> dict[UUID, Share]:
    """Those in use, with these ids."""
    query = select(*(shares.c[name] for name in _SHARE)).where(shares.c.id.in_(share_ids), shares.c.ended_at.is_(None))
    return {share.id: share for share in map(_share, await connection.execute(query))}


async def list_shares(
    connection: AsyncConnection, page: PageParams, supplier_id: UUID | None
) -> tuple[list[Share], str | None]:
    """Those in use, the newest first."""
    query = select(*(shares.c[name] for name in _SHARE)).where(shares.c.ended_at.is_(None))
    if supplier_id is not None:
        query = query.where(shares.c.supplier_id == supplier_id)
    query_id = query_digest("suppliers.shares", str(supplier_id))
    rows, cursor = await paginate(connection, query, [shares.c.id], page, query_id=query_id, descending=True)
    return [_share(row) for row in rows], cursor


async def read_items(connection: AsyncConnection, share_id: UUID) -> list[ShareItem]:
    query = select(share_items.c.item_code, share_items.c.own_code).where(share_items.c.share_id == share_id)
    return [ShareItem(*row) for row in await connection.execute(query.order_by(share_items.c.item_code))]


async def count_shares(connection: AsyncConnection, supplier_id: UUID) -> int:
    query = (
        select(func.count()).select_from(shares).where(shares.c.supplier_id == supplier_id, shares.c.ended_at.is_(None))
    )
    return int((await connection.execute(query)).scalar_one())


async def shared_lines(connection: AsyncConnection, *, but: UUID | None = None) -> int:
    """The lines of the tenant's shares in use."""
    query = select(func.coalesce(func.sum(shares.c.lines), 0)).where(shares.c.ended_at.is_(None))
    if but is not None:
        query = query.where(shares.c.id != but)
    return int((await connection.execute(query)).scalar_one())


def _terms(terms: ShareTerms) -> dict[str, object]:
    return {
        "name": terms.name,
        "scope": terms.scope,
        "by_location": terms.by_location,
        "locations": None if terms.locations is None else list(terms.locations),
        "periods": terms.periods,
        "lines": terms.lines,
    }


async def insert_share(
    connection: AsyncConnection, tenant_id: UUID, share_id: UUID, supplier_id: UUID, terms: ShareTerms, by: str
) -> None:
    values = {"tenant_id": tenant_id, "id": share_id, "supplier_id": supplier_id, "revision": 1, "created_by": by}
    await connection.execute(insert(shares).values(**values, **_terms(terms)))
    await _insert_items(connection, tenant_id, share_id, terms.items)


async def replace_share(connection: AsyncConnection, tenant_id: UUID, share: Share, terms: ShareTerms, by: str) -> None:
    values = {**_terms(terms), "revision": share.revision + 1, "changed_by": by, "changed_at": _NOW}
    await connection.execute(update(shares).where(shares.c.id == share.id).values(values))
    await connection.execute(delete(share_items).where(share_items.c.share_id == share.id))
    await _insert_items(connection, tenant_id, share.id, terms.items)


async def _insert_items(
    connection: AsyncConnection, tenant_id: UUID, share_id: UUID, items: Sequence[ShareItem]
) -> None:
    rows = [
        {"tenant_id": tenant_id, "share_id": share_id, "item_code": item.item_code, "own_code": item.own_code}
        for item in items
    ]
    await connection.execute(insert(share_items), rows)


async def end_share(connection: AsyncConnection, share_id: UUID, by: str) -> None:
    """The share, and what was sent of it: from the commit on nobody reads it."""
    await connection.execute(update(shares).where(shares.c.id == share_id).values(ended_by=by, ended_at=_NOW))
    await _close(connection, copies.c.share_id == share_id, CopyStatus.WITHDRAWN, by)


# ---- copies ----------------------------------------------------------------------------------------------- #

_COPY = tuple(name for name in Copy.__dataclass_fields__ if name not in ("openings", "first_opened_at"))


def _copies() -> Select[Any]:
    opened = select(func.count(), func.min(copy_openings.c.opened_at)).where(
        copy_openings.c.tenant_id == copies.c.tenant_id, copy_openings.c.copy_id == copies.c.id
    )
    seen = opened.lateral("seen")
    columns = list(seen.c)
    return select(
        *(copies.c[name] for name in _COPY), columns[0].label("openings"), columns[1].label("first_opened_at")
    ).select_from(copies.join(seen, text("true")))


def _copy(row: Row[Any]) -> Copy:
    values = dict(row._mapping)
    values["status"] = CopyStatus(values["status"])
    for name in ("starts", "missing", "missing_locations"):
        values[name] = None if values[name] is None else tuple(values[name])
    return Copy(**values)


async def get_copy(connection: AsyncConnection, copy_id: UUID) -> Copy | None:
    row = (await connection.execute(_copies().where(copies.c.id == copy_id))).one_or_none()
    return None if row is None else _copy(row)


async def copies_with(connection: AsyncConnection, copy_ids: Collection[UUID]) -> dict[UUID, Copy]:
    return {copy.id: copy for copy in map(_copy, await connection.execute(_copies().where(copies.c.id.in_(copy_ids))))}


async def list_copies(connection: AsyncConnection, page: PageParams, share_id: UUID) -> tuple[list[Copy], str | None]:
    """Of a share, the newest first."""
    query = _copies().where(copies.c.share_id == share_id)
    query_id = query_digest("suppliers.copies", str(share_id))
    rows, cursor = await paginate(connection, query, [copies.c.id], page, query_id=query_id, descending=True)
    return [_copy(row) for row in rows], cursor


async def insert_copies(connection: AsyncConnection, rows: Sequence[Mapping[str, object]]) -> None:
    await connection.execute(insert(copies), rows)


async def replace_coming(connection: AsyncConnection, share_ids: Collection[UUID], by: str) -> None:
    """The copies of these shares that were on their way make room for new ones."""
    await _close(connection, copies.c.share_id.in_(share_ids) & copies.c.status.in_(_COMING), CopyStatus.REPLACED, by)


async def open_copies(connection: AsyncConnection, chosen: Collection[Copy], by: str) -> None:
    """Send them. What the supplier read of their shares until now is replaced."""
    share_ids = [copy.share_id for copy in chosen]
    was_open = copies.c.share_id.in_(share_ids) & (copies.c.status == CopyStatus.OPEN.value)
    await _close(connection, was_open, CopyStatus.REPLACED, by)
    await connection.execute(
        update(copies)
        .where(copies.c.id.in_([copy.id for copy in chosen]))
        .values(status=CopyStatus.OPEN.value, sent_by=by)
    )


async def withdraw_copy(connection: AsyncConnection, copy_id: UUID, by: str) -> None:
    await _close(connection, copies.c.id == copy_id, CopyStatus.WITHDRAWN, by)


async def _close(connection: AsyncConnection, which: Any, to: CopyStatus, by: str) -> None:  # noqa: ANN401 - a condition
    going = copies.c.status.in_((*_COMING, CopyStatus.OPEN.value))
    await connection.execute(update(copies).where(which, going).values(status=to.value, closed_by=by))


async def read_lines(connection: AsyncConnection, copy_id: UUID, page: PageParams) -> tuple[list[CopyLine], str | None]:
    names = tuple(CopyLine.__dataclass_fields__)
    query = select(*(copy_lines.c[name] for name in names)).where(copy_lines.c.copy_id == copy_id)
    query_id = query_digest("suppliers.copy_lines", str(copy_id))
    rows, cursor = await paginate(connection, query, [copy_lines.c.place], page, query_id=query_id)
    return [CopyLine(**row._mapping) for row in rows], cursor


# ---- the worker's side ------------------------------------------------------------------------------------ #


async def next_preparing(connection: AsyncConnection, *, tried: bool = False) -> Copy | None:
    """The oldest one; with `tried`, only if a worker has begun with it. The worker's role does not see who opened a
    copy, so this says nothing of that."""
    waiting = select(copies.c.id).where(copies.c.status == CopyStatus.PREPARING.value)
    oldest = waiting.order_by(copies.c.id).limit(1).scalar_subquery()
    query = select(*(copies.c[name] for name in _COPY)).where(copies.c.id == oldest)
    if tried:
        query = query.where(copies.c.tried_at.is_not(None))
    row = (await connection.execute(query)).one_or_none()
    return None if row is None else _copy(row)


async def mark_tried(connection: AsyncConnection, copy_id: UUID) -> None:
    await connection.execute(update(copies).where(copies.c.id == copy_id).values(tried_at=func.now()))


async def still_preparing(connection: AsyncConnection, copy_id: UUID) -> bool:
    """Whether the copy is still to be written; it stays so until this transaction ends."""
    query = select(copies.c.status).where(copies.c.id == copy_id).with_for_update()
    return (await connection.execute(query)).scalar() == CopyStatus.PREPARING.value


async def insert_lines(connection: AsyncConnection, tenant_id: UUID, copy_id: UUID, lines: Sequence[CopyLine]) -> None:
    names = tuple(CopyLine.__dataclass_fields__)
    rows = [
        {"tenant_id": tenant_id, "copy_id": copy_id, **{name: getattr(line, name) for name in names}} for line in lines
    ]
    if rows:
        await connection.execute(insert(copy_lines), rows)


async def finish_copy(connection: AsyncConnection, copy_id: UUID, **values: object) -> None:
    await connection.execute(update(copies).where(copies.c.id == copy_id).values(**values))


def _old() -> Any:  # noqa: ANN401 - a condition
    return copies.c.lines_deleted_at.is_(None) & (copies.c.closed_at < func.now() - LINES_KEPT)


async def delete_old_lines(connection: AsyncConnection) -> int:
    """The numbers of the oldest copy that nobody has read for `LINES_KEPT`. How many copies that were: 0 or 1."""
    query = select(copies.c.id).where(_old()).order_by(copies.c.closed_at).limit(1)
    found = (await connection.execute(query)).scalar()
    if found is None:
        return 0
    await connection.execute(delete(copy_lines).where(copy_lines.c.copy_id == found))
    await connection.execute(update(copies).where(copies.c.id == found).values(lines_deleted_at=_NOW))
    return 1


async def copies_due(connection: AsyncConnection) -> tuple[bool, datetime | None]:
    """Whether the worker has something to do now, and when the lines of the next closed copy are to go."""
    waiting = select(copies.c.id).where(copies.c.status == CopyStatus.PREPARING.value).limit(1)
    if (await connection.execute(waiting)).first() is not None:
        return True, None
    oldest = select(func.min(copies.c.closed_at), func.now()).where(copies.c.lines_deleted_at.is_(None))
    closed_at, now = (await connection.execute(oldest)).one()
    if closed_at is None:
        return False, None
    return closed_at + LINES_KEPT <= now, closed_at + LINES_KEPT
