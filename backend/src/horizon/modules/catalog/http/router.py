"""HTTP routes of the catalog module: master data and hierarchies (issue #81, 09-api-design §4).

- The tenant comes only from the verified access token; another tenant's entity is not found (404).
- `data.ingest` writes entities, as it loads them by file; `hierarchies.configure` writes hierarchies; any role reads.
- Items, locations, customers and channels have the same six operations, built by `_entity_routes`.
- Large catalogs and trees come by file (`POST /v1/uploads`): a request body is at most 1 MiB.
"""

# No `from __future__ import annotations` here: `_entity_routes` annotates its routes with the models it is given,
# and FastAPI reads those annotations as objects.

from collections.abc import Callable
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Path, Query
from fastapi.responses import JSONResponse, Response
from pydantic import AwareDatetime

from horizon.core.auditing import audited
from horizon.core.http.contract import raises
from horizon.core.http.conventions import api_router
from horizon.core.http.data_scope import inside, no_planning_data, whole_tenant
from horizon.core.http.idempotency import IdempotentRequest, idempotency
from horizon.core.http.identity import Identity
from horizon.core.http.pagination import CursorPage, PageParams, page_params
from horizon.core.http.permissions import require_permission
from horizon.core.http.preconditions import IfMatch, quoted
from horizon.core.http.resources import Database
from horizon.core.permissions import Permission
from horizon.modules.audit.api import Caller
from horizon.modules.catalog.application import entities, hierarchies
from horizon.modules.catalog.domain.errors import (
    EntityExists,
    EntityNotFound,
    HierarchyVersionConflict,
    HierarchyVersionNotFound,
    InvalidAttributes,
    InvalidDataset,
    InvalidHierarchy,
    MasterDataRejected,
)
from horizon.modules.catalog.domain.hierarchy_versions import Leaf, Level, Node
from horizon.modules.catalog.http import schemas

router = api_router(tags=["catalog"])

READ = Depends(require_permission(Permission.DATA_READ))
WRITE = Depends(require_permission(Permission.DATA_INGEST))
NAMES = no_planning_data("names, codes and attributes of master data, which everyone may see")
CONFIGURE = Depends(require_permission(Permission.HIERARCHIES_CONFIGURE))

Page = Annotated[PageParams, Depends(page_params)]
Idempotent = Annotated[IdempotentRequest, Depends(idempotency)]
AsOf = Annotated[AwareDatetime | None, Query(description="Answer with the values that were valid at this time")]
VersionNumber = Annotated[int, Path(ge=1, le=2**31 - 1)]

ETAG = {"ETag": {"description": "The version, for If-Match (09-api-design §3.5)", "schema": {"type": "string"}}}


def _entity_routes[In: schemas.EntityValues, Values: schemas.EntityValues](
    router: APIRouter,
    dataset: str,
    *,
    create: type[In],
    values: type[Values],
    out: type[schemas.EntityOut],
    version_out: type[schemas.VersionOut],
    shown: Callable[..., object] = NAMES,
) -> None:
    """The routes of one dataset, under `/{dataset}`."""
    singular = dataset.removesuffix("s")
    path, one = f"/{dataset}", f"/{dataset}/{{{singular}_id}}"
    entity = Path(alias=f"{singular}_id")

    @router.post(
        path,
        status_code=201,
        response_model=schemas.CreatedOut,
        name=f"create_{singular}",
        dependencies=[WRITE, Depends(whole_tenant)],
    )
    @audited("master_data.created")
    @raises(EntityExists, InvalidDataset, InvalidAttributes, MasterDataRejected)
    async def create_entity(
        body: create,  # type: ignore[valid-type]  # a class, given by the caller
        identity: Identity,
        actor: Caller,
        idempotent: Idempotent,
        database: Database,
    ) -> Response:
        """Add one. Its code must be new: change an inactive one or a placeholder instead."""
        async with database.transaction(identity.tenant) as connection:

            async def add() -> Response:
                entity_id = await entities.create_entity_in(
                    connection,
                    identity.tenant,
                    dataset,
                    body.row(),  # type: ignore[attr-defined]
                    actor=actor,
                )
                location = {"Location": f"/v1/{dataset}/{entity_id}"}
                return JSONResponse({"id": str(entity_id)}, status_code=201, headers=location)

            return await idempotent.respond(connection, add)

    @router.get(
        path,
        response_model=CursorPage[out],  # type: ignore[valid-type]
        name=f"list_{dataset}",
        dependencies=[READ, Depends(shown)],
    )
    @raises()
    async def list_entities(
        identity: Identity,
        database: Database,
        page: Page,
        code: Annotated[str | None, Query(max_length=64, description="Only the one with this code")] = None,
        active: Annotated[bool | None, Query(description="Only active, or only inactive, ones")] = None,
        as_of: AsOf = None,
    ) -> CursorPage[schemas.EntityOut]:
        """Active and inactive ones, by code."""
        found, cursor = await entities.list_entities(
            database, identity.tenant, dataset, page, code=code, active=active, as_of=as_of
        )
        return CursorPage[schemas.EntityOut](items=[out.of(record) for record in found], next_cursor=cursor)

    @router.get(
        one,
        response_model=out,
        responses={200: {"headers": ETAG}},
        name=f"read_{singular}",
        dependencies=[READ, Depends(shown)],
    )
    @raises(EntityNotFound)
    async def read_entity(
        entity_id: Annotated[UUID, entity],
        identity: Identity,
        database: Database,
        response: Response,
        as_of: AsOf = None,
    ) -> schemas.EntityOut:
        """One, now or as of a time. The `ETag`, for a change, comes only with the current one."""
        record = await entities.get_entity(database, identity.tenant, dataset, entity_id, as_of=as_of)
        if as_of is None:
            response.headers["ETag"] = quoted(record.tag)
        return out.of(record)

    @router.put(
        one,
        response_model=out,
        responses={200: {"headers": ETAG}},
        name=f"replace_{singular}",
        dependencies=[WRITE, Depends(whole_tenant)],
    )
    @audited("master_data.updated")
    @raises(EntityNotFound, InvalidDataset, InvalidAttributes, MasterDataRejected)
    async def replace_entity(
        entity_id: Annotated[UUID, entity],
        body: values,  # type: ignore[valid-type]  # a class, given by the caller
        expected: IfMatch,
        identity: Identity,
        actor: Caller,
        database: Database,
        response: Response,
    ) -> schemas.EntityOut:
        """Replace every value but the code, and make it active. The values before stay in its versions."""
        record = await entities.replace_entity(
            database,
            identity.tenant,
            dataset,
            entity_id,
            body.row(),  # type: ignore[attr-defined]
            expected=expected,
            actor=actor,
        )
        response.headers["ETag"] = quoted(record.tag)
        return out.of(record)

    @router.delete(
        one,
        status_code=204,
        response_class=Response,
        name=f"deactivate_{singular}",
        dependencies=[WRITE, Depends(whole_tenant)],
    )
    @audited("master_data.deactivated")
    @raises(EntityNotFound, MasterDataRejected)
    async def deactivate_entity(
        entity_id: Annotated[UUID, entity], identity: Identity, actor: Caller, database: Database
    ) -> Response:
        """Make it inactive: master data is never deleted. Doing it again changes nothing, and a `PUT` or a load makes
        it active again."""
        await entities.deactivate_entity(database, identity.tenant, dataset, entity_id, actor=actor)
        return Response(status_code=204)

    @router.get(
        f"{one}/versions",
        response_model=CursorPage[version_out],  # type: ignore[valid-type]
        name=f"list_{singular}_versions",
        dependencies=[READ, Depends(shown)],
    )
    @raises(EntityNotFound)
    async def list_versions(
        entity_id: Annotated[UUID, entity], identity: Identity, database: Database, page: Page
    ) -> CursorPage[schemas.VersionOut]:
        """Every version it had, the newest first, with the time each was valid."""
        found, cursor = await entities.list_entity_versions(database, identity.tenant, dataset, entity_id, page)
        versions: list[schemas.VersionOut] = [version_out.of_version(version) for version in found]
        return CursorPage[schemas.VersionOut](items=versions, next_cursor=cursor)


_entity_routes(
    router,
    "items",
    create=schemas.ItemIn,
    values=schemas.ItemValues,
    out=schemas.ItemOut,
    version_out=schemas.ItemVersionOut,
    shown=inside,  # what an item costs
)
_entity_routes(
    router,
    "locations",
    create=schemas.LocationIn,
    values=schemas.LocationValues,
    out=schemas.LocationOut,
    version_out=schemas.LocationVersionOut,
)
_entity_routes(
    router,
    "customers",
    create=schemas.CustomerIn,
    values=schemas.CustomerValues,
    out=schemas.CustomerOut,
    version_out=schemas.CustomerVersionOut,
)
_entity_routes(
    router,
    "channels",
    create=schemas.ChannelIn,
    values=schemas.ChannelValues,
    out=schemas.ChannelOut,
    version_out=schemas.ChannelVersionOut,
)


@router.get(
    "/hierarchies", dependencies=[READ, Depends(no_planning_data("the trees themselves, which everyone may see"))]
)
@raises()
async def list_hierarchies(
    identity: Identity, database: Database, page: Page
) -> CursorPage[schemas.HierarchyVersionOut]:
    """The latest version of each hierarchy the tenant has: at most `product`, `location`, `customer`, `channel`."""
    found, cursor = await hierarchies.list_hierarchies(database, identity.tenant, page)
    return CursorPage(items=[schemas.HierarchyVersionOut.of(version) for version in found], next_cursor=cursor)


@router.post(
    "/hierarchies/{hierarchy}/versions",
    status_code=201,
    response_model=schemas.AddedVersionOut,
    responses={200: {"model": schemas.AddedVersionOut, "description": "The tree equals the latest version"}},
    dependencies=[CONFIGURE, Depends(whole_tenant)],
)
@audited("hierarchy.version_added")
@raises(InvalidDataset, InvalidHierarchy, HierarchyVersionConflict, MasterDataRejected)
async def add_hierarchy_version(
    hierarchy: schemas.Hierarchy,
    body: schemas.TreeIn,
    identity: Identity,
    actor: Caller,
    idempotent: Idempotent,
    database: Database,
) -> Response:
    """Make a whole tree the hierarchy's next version. Versions never change; a tree equal to the latest one adds
    none and answers `200`. A tree over 1 MiB comes by file."""
    async with database.transaction(identity.tenant) as connection:

        async def add() -> Response:
            version, added = await hierarchies.add_hierarchy_version_in(
                connection,
                identity.tenant,
                hierarchy,
                [Level(level.level, level.name) for level in body.levels],
                [Node(node.node_code, node.name, node.level, node.parent_code) for node in body.nodes],
                [Leaf(leaf.member_code, leaf.node_code) for leaf in body.leaves],
                base_version=body.base_version,
                actor=actor,
            )
            return JSONResponse(
                {"hierarchy": hierarchy, "version": version},
                status_code=201 if added else 200,
                headers={"Location": f"/v1/hierarchies/{hierarchy}/versions/{version}"},
            )

        return await idempotent.respond(connection, add)


@router.get(
    "/hierarchies/{hierarchy}/versions",
    dependencies=[READ, Depends(no_planning_data("the trees themselves, which everyone may see"))],
)
@raises()
async def list_hierarchy_versions(
    hierarchy: schemas.Hierarchy, identity: Identity, database: Database, page: Page
) -> CursorPage[schemas.HierarchyVersionOut]:
    """The hierarchy's versions, the newest first."""
    found, cursor = await hierarchies.list_hierarchy_versions(database, identity.tenant, hierarchy, page)
    return CursorPage(items=[schemas.HierarchyVersionOut.of(version) for version in found], next_cursor=cursor)


@router.get(
    "/hierarchies/{hierarchy}/versions/{version}",
    dependencies=[READ, Depends(no_planning_data("the trees themselves, which everyone may see"))],
)
@raises(HierarchyVersionNotFound)
async def read_hierarchy_version(
    hierarchy: schemas.Hierarchy, version: VersionNumber, identity: Identity, database: Database
) -> schemas.HierarchyVersionDetailOut:
    """One version and its levels."""
    found, levels = await hierarchies.get_hierarchy_version(database, identity.tenant, hierarchy, version)
    return schemas.HierarchyVersionDetailOut.of_levels(found, levels)


@router.get(
    "/hierarchies/{hierarchy}/versions/{version}/nodes",
    dependencies=[READ, Depends(no_planning_data("the trees themselves, which everyone may see"))],
)
@raises(HierarchyVersionNotFound)
async def list_hierarchy_nodes(
    hierarchy: schemas.Hierarchy, version: VersionNumber, identity: Identity, database: Database, page: Page
) -> CursorPage[schemas.NodeModel]:
    """The version's nodes above the leaves, by code."""
    found, cursor = await hierarchies.list_nodes(database, identity.tenant, hierarchy, version, page)
    return CursorPage(items=[schemas.NodeModel.of(node) for node in found], next_cursor=cursor)


@router.get(
    "/hierarchies/{hierarchy}/versions/{version}/leaves",
    dependencies=[READ, Depends(no_planning_data("the trees themselves, which everyone may see"))],
)
@raises(HierarchyVersionNotFound)
async def list_hierarchy_leaves(
    hierarchy: schemas.Hierarchy, version: VersionNumber, identity: Identity, database: Database, page: Page
) -> CursorPage[schemas.LeafModel]:
    """The version's leaves, by their item, location, customer or channel code, and the node each is under."""
    found, cursor = await hierarchies.list_leaves(database, identity.tenant, hierarchy, version, page)
    return CursorPage(items=[schemas.LeafModel.of(leaf) for leaf in found], next_cursor=cursor)
