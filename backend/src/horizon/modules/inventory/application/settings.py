"""A tenant's segmentation settings: read and saved through the API, read by its runs. No `ml`: the API runs this."""

from __future__ import annotations

from datetime import datetime

from horizon.core.ids import uuid7
from horizon.core.tenancy import TenantContext
from horizon.core.unit_of_work import UnitOfWork
from horizon.modules.audit import api as audit
from horizon.modules.inventory.domain.segmentation import SegmentationSettings
from horizon.modules.inventory.infrastructure import settings_table

SETTINGS = "segmentation_settings"  # the audit target's type


async def get_settings(
    unit_of_work: UnitOfWork, context: TenantContext, before: datetime | None = None
) -> SegmentationSettings:
    """The tenant's settings now, or as they were just before `before`; the defaults if it never saved any."""
    async with unit_of_work.transaction(context) as connection:
        return await settings_table.read_settings(connection, before)


async def save_settings(
    unit_of_work: UnitOfWork, context: TenantContext, settings: SegmentationSettings, *, actor: audit.Actor
) -> None:
    """Use `settings` for the runs registered from now on. Saving what is set records nothing."""
    async with unit_of_work.transaction(context) as connection:
        await settings_table.lock_settings(connection, context.tenant_id)
        if await settings_table.read_settings(connection) == settings:
            return
        settings_id = uuid7()
        await settings_table.insert_settings(connection, context.tenant_id, settings_id, settings)
        await audit.record(
            connection, context.tenant_id, actor, "segmentation_settings.changed", target=(SETTINGS, settings_id)
        )
