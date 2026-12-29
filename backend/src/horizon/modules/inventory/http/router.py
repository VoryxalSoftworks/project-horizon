"""HTTP routes of the inventory module: the tenant's segmentation settings (06-inventory-optimization §5; #111), and
the lead times, review periods and service levels its item-locations are planned with (§2 to §4; #33).

Any role reads them; `inventory_policies.manage` saves them. This router imports nothing from the `ml` dependency
group, which the API's image does not have: the API imports it directly, not through the module's `api.py`.
"""

from __future__ import annotations

from typing import Annotated

from fastapi import Depends, Query
from pydantic import BaseModel, ConfigDict, Field

from horizon.core.auditing import audited
from horizon.core.canonical.contracts import MAX_DAYS
from horizon.core.http.contract import raises
from horizon.core.http.conventions import api_router
from horizon.core.http.data_scope import OutsideDataScope, inside, no_planning_data, whole_tenant
from horizon.core.http.identity import Identity
from horizon.core.http.pagination import CursorPage, PageParams, page_params
from horizon.core.http.permissions import require_permission
from horizon.core.http.resources import Database
from horizon.core.permissions import Permission
from horizon.modules.audit.api import Caller
from horizon.modules.inventory.application import policies as policy_service
from horizon.modules.inventory.application import settings as service
from horizon.modules.inventory.domain.errors import (
    InvalidInventoryPolicy,
    InvalidSegmentationSettings,
    UnknownItemLocations,
)
from horizon.modules.inventory.domain.policies import ItemLocation, ItemLocationPolicy, PolicyValues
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


@router.get(
    "/inventory/segmentation-settings",
    dependencies=[
        Depends(require_permission(Permission.DATA_READ)),
        Depends(no_planning_data("the thresholds of the classes")),
    ],
)
@raises()
async def read_segmentation_settings(identity: Identity, database: Database) -> SegmentationSettingsBody:
    """How the tenant's forecast runs segment item-locations; the defaults until it saves its own."""
    return SegmentationSettingsBody.of(await service.get_settings(database, identity.tenant))


@router.put(
    "/inventory/segmentation-settings",
    dependencies=[Depends(require_permission(Permission.INVENTORY_POLICIES_MANAGE)), Depends(whole_tenant)],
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


MAX_POLICIES = 500  # item-locations of one save
Days = Annotated[float, Field(ge=0, le=MAX_DAYS, allow_inf_nan=False)]
Code = Annotated[str, Field(min_length=1, max_length=256)]


class PolicyDefaultsBody(BaseModel):
    """For item-locations without a value of their own or in master data. The default service levels are by segment."""

    model_config = ConfigDict(extra="forbid")

    lead_time_days: Days | None = Field(
        default=None, description="Without one here, of its own or in master data, an item-location gets no levels"
    )
    lead_time_deviation_days: Days | None = Field(
        default=None, description="Standard deviation; without one, the lead time is taken as constant"
    )
    review_days: Days | None = Field(
        default=None, description="Days between orders; 7 without one, and 0 for orders at any time"
    )

    @classmethod
    def of(cls, values: PolicyValues) -> PolicyDefaultsBody:
        return cls(
            lead_time_days=values.lead_time_days,
            lead_time_deviation_days=values.lead_time_deviation_days,
            review_days=values.review_days,
        )


class ItemLocationPolicyBody(PolicyDefaultsBody):
    """An item-location's own values. Master data, then the defaults, give the ones left out; with none, it has none."""

    item_code: Code
    location_code: Code | None = Field(default=None, description="Left out when the demand has no locations")
    service_level: Share | None = Field(
        default=None, description="Cycle service level, 0 to 1, in place of its segment's"
    )

    @classmethod
    def of_policy(cls, policy: ItemLocationPolicy) -> ItemLocationPolicyBody:
        values = policy.values
        return cls(
            item_code=policy.of.item_code,
            location_code=policy.of.location_code,
            lead_time_days=values.lead_time_days,
            lead_time_deviation_days=values.lead_time_deviation_days,
            review_days=values.review_days,
            service_level=values.service_level,
        )

    def policy(self) -> ItemLocationPolicy:
        values = PolicyValues(self.lead_time_days, self.lead_time_deviation_days, self.review_days, self.service_level)
        return ItemLocationPolicy(ItemLocation(self.item_code, self.location_code), values)


class PoliciesBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    policies: list[ItemLocationPolicyBody] = Field(min_length=1, max_length=MAX_POLICIES)


class PoliciesSaved(BaseModel):
    changed: int = Field(description="Item-locations whose values were not these already")


@router.get(
    "/inventory/policy-defaults",
    dependencies=[
        Depends(require_permission(Permission.DATA_READ)),
        Depends(no_planning_data("the defaults of the classes")),
    ],
)
@raises()
async def read_policy_defaults(identity: Identity, database: Database) -> PolicyDefaultsBody:
    """The lead time and review period where policies and master data have none; empty until the tenant saves some."""
    return PolicyDefaultsBody.of(await policy_service.get_defaults(database, identity.tenant))


@router.put(
    "/inventory/policy-defaults",
    dependencies=[Depends(require_permission(Permission.INVENTORY_POLICIES_MANAGE)), Depends(whole_tenant)],
)
@audited("inventory_policies.changed")
@raises(InvalidInventoryPolicy)
async def save_policy_defaults(
    body: PolicyDefaultsBody, identity: Identity, actor: Caller, database: Database
) -> PolicyDefaultsBody:
    """Applies to forecast runs registered from now on. The inventory policies of earlier runs do not change."""
    values = PolicyValues(body.lead_time_days, body.lead_time_deviation_days, body.review_days)
    await policy_service.save_defaults(database, identity.tenant, values, actor=actor)
    return body


@router.get("/inventory/policies", dependencies=[Depends(require_permission(Permission.DATA_READ)), Depends(inside)])
@raises()
async def list_policies(
    identity: Identity,
    database: Database,
    page: Annotated[PageParams, Depends(page_params)],
    item_code: Annotated[str | None, Query(min_length=1, max_length=256)] = None,
) -> CursorPage[ItemLocationPolicyBody]:
    """The item-locations with a lead time, review period or service level of their own, by item and location."""
    found, cursor = await policy_service.list_policies(database, identity.tenant, page, item_code)
    return CursorPage(items=[ItemLocationPolicyBody.of_policy(policy) for policy in found], next_cursor=cursor)


@router.put(
    "/inventory/policies",
    dependencies=[Depends(require_permission(Permission.INVENTORY_POLICIES_MANAGE)), Depends(inside)],
)
@audited("inventory_policies.changed")
@raises(OutsideDataScope, InvalidInventoryPolicy, UnknownItemLocations)
async def save_policies(body: PoliciesBody, identity: Identity, actor: Caller, database: Database) -> PoliciesSaved:
    """Replace what these item-locations have of their own: all of them, or none if one is refused. The others stay.
    Applies to forecast runs registered from now on."""
    policies = [given.policy() for given in body.policies]
    return PoliciesSaved(changed=await policy_service.save_policies(database, identity.tenant, policies, actor=actor))
