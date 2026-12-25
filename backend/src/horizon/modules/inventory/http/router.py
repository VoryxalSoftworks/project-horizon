"""HTTP routes of the inventory module: the tenant's segmentation settings (06-inventory-optimization §5; #111).

Any role reads them; `inventory_policies.manage` saves them. This router imports nothing from the `ml` dependency
group, which the API's image does not have: the API imports it directly, not through the module's `api.py`.
"""

from __future__ import annotations

from typing import Annotated

from fastapi import Depends
from pydantic import BaseModel, ConfigDict, Field

from horizon.core.auditing import audited
from horizon.core.http.contract import raises
from horizon.core.http.conventions import api_router
from horizon.core.http.identity import Identity
from horizon.core.http.permissions import require_permission
from horizon.core.http.resources import Database
from horizon.core.permissions import Permission
from horizon.modules.audit.api import Caller
from horizon.modules.inventory.application import settings as service
from horizon.modules.inventory.domain.errors import InvalidSegmentationSettings
from horizon.modules.inventory.domain.segmentation import SegmentationSettings

router = api_router(tags=["inventory"])

Share = Annotated[float, Field(gt=0, lt=1, allow_inf_nan=False)]
Variation = Annotated[float, Field(gt=0, le=100, allow_inf_nan=False)]


class ServiceLevels(BaseModel):
    """The default service level of each segment, 0 to 1: `AX` is high value and steady demand."""

    model_config = ConfigDict(extra="forbid")

    AX: Share
    AY: Share
    AZ: Share
    BX: Share
    BY: Share
    BZ: Share
    CX: Share
    CY: Share
    CZ: Share


class SegmentationSettingsBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    a_share: Share = Field(description="Class A is the item-locations that make this share of the value")
    b_share: Share = Field(description="Class B goes on to this share, above `a_share`; the rest is C")
    x_limit: Variation = Field(description="Highest coefficient of variation of the de-seasonalised demand in X")
    y_limit: Variation = Field(description="Highest in Y, above `x_limit`; the rest is Z")
    service_levels: ServiceLevels

    @classmethod
    def of(cls, settings: SegmentationSettings) -> SegmentationSettingsBody:
        return cls(
            a_share=settings.a_share,
            b_share=settings.b_share,
            x_limit=settings.x_limit,
            y_limit=settings.y_limit,
            service_levels=ServiceLevels(**settings.service_levels),
        )


@router.get("/inventory/segmentation-settings", dependencies=[Depends(require_permission(Permission.DATA_READ))])
@raises()
async def read_segmentation_settings(identity: Identity, database: Database) -> SegmentationSettingsBody:
    """How the tenant's forecast runs segment item-locations; the defaults until it saves its own."""
    return SegmentationSettingsBody.of(await service.get_settings(database, identity.tenant))


@router.put(
    "/inventory/segmentation-settings",
    dependencies=[Depends(require_permission(Permission.INVENTORY_POLICIES_MANAGE))],
)
@audited("segmentation_settings.changed")
@raises(InvalidSegmentationSettings)
async def save_segmentation_settings(
    body: SegmentationSettingsBody, identity: Identity, actor: Caller, database: Database
) -> SegmentationSettingsBody:
    """Applies to forecast runs registered from now on. The segments of earlier runs do not change."""
    settings = SegmentationSettings(
        body.a_share, body.b_share, body.x_limit, body.y_limit, body.service_levels.model_dump()
    )
    await service.save_settings(database, identity.tenant, settings, actor=actor)
    return body
