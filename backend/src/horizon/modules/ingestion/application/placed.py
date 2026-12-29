"""Uploads whose file the platform puts in place itself (a trial's sample data, #49), not a tenant with a URL.

A worker writes the file, then the API's side records the upload with the file's real size. From there it is an upload
like any other: `complete_upload` starts its inspection. Always Parquet.
"""

from __future__ import annotations

from typing import IO
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncConnection

from horizon.core.lake import LakeLayout, TenantLake, file_key
from horizon.core.platform.object_storage import ObjectStorage
from horizon.core.tenancy import TenantContext
from horizon.modules.audit.api import Actor
from horizon.modules.ingestion.application.uploads import record_request
from horizon.modules.ingestion.domain.uploads import CONTENT_TYPE_OF, FileFormat, stored_name

_FORMAT = FileFormat.PARQUET


async def place_upload(storage: ObjectStorage, context: TenantContext, upload_id: UUID, body: IO[bytes]) -> None:
    """Write the file of the upload `upload_id`, over one that is there. Needs a worker's lake identity."""
    lake = TenantLake(storage, context)
    await lake.write_file(lake.layout.uploads(upload_id), stored_name(_FORMAT), body, CONTENT_TYPE_OF[_FORMAT])


async def record_placed_upload(
    connection: AsyncConnection, context: TenantContext, upload_id: UUID, *, filename: str, size: int, actor: Actor
) -> None:
    """Record, in the caller's tenant transaction, the upload whose file `place_upload` wrote."""
    key = file_key(LakeLayout(context).uploads(upload_id), stored_name(_FORMAT))
    await record_request(
        connection, context, upload_id, filename=filename, fmt=_FORMAT, size=size, key=key, actor=actor
    )
