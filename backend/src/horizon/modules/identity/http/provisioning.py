"""The keys of a company's directory, for the company sign-in screen (issue #592). They are made and revoked as every
API key, at `/v1/api-keys`."""

from __future__ import annotations

from datetime import UTC, datetime
from uuid import UUID

from fastapi import Depends
from pydantic import BaseModel, ConfigDict, Field

from horizon.core.http.contract import raises
from horizon.core.http.conventions import api_router
from horizon.core.http.identity import Identity
from horizon.core.http.permissions import require_permission
from horizon.core.http.resources import Database
from horizon.core.permissions import Permission
from horizon.modules.identity.application import keys
from horizon.modules.identity.domain.keys import MAX_PROVISIONING, KeyInfo, ends_soon

router = api_router(tags=["identity"])


class _Model(BaseModel):
    model_config = ConfigDict(extra="forbid")


class ProvisioningKeyOut(_Model):
    id: UUID
    name: str
    created_by: str = Field(description="The id of the user who made it")
    created_at: datetime
    expires_at: datetime
    ends_soon: bool = Field(description="Within 30 days")
    revoked_at: datetime | None = Field(description="Null while it is not revoked")
    last_used_at: datetime | None = Field(
        description="When the directory last called with it, up to two minutes late; null before the first call"
    )

    @classmethod
    def of(cls, key: KeyInfo, now: datetime) -> ProvisioningKeyOut:
        return cls(
            id=key.id,
            name=key.name,
            created_by=key.created_by,
            created_at=key.created_at,
            expires_at=key.expires_at,
            ends_soon=ends_soon(key, now),
            revoked_at=key.revoked_at,
            last_used_at=key.last_used_at,
        )


class ProvisioningKeysOut(_Model):
    keys: list[ProvisioningKeyOut] = Field(
        description=f"The keys that work, the newest first: at most {MAX_PROVISIONING}"
    )
    last_ended: ProvisioningKeyOut | None = Field(
        description="When no key works, the one that ended or was revoked last"
    )
    last_called_at: datetime | None = Field(
        description="When the directory last called, with whichever key; null when no call was recorded"
    )


@router.get("/provisioning/keys", dependencies=[Depends(require_permission(Permission.API_KEYS_MANAGE))])
@raises()
async def read_provisioning_keys(identity: Identity, database: Database) -> ProvisioningKeysOut:
    """The keys with which the company's directory provisions people (SCIM), and when it last called. Never the keys
    themselves."""
    found = await keys.read_provisioning(database, identity.tenant)
    now = datetime.now(UTC)
    return ProvisioningKeysOut(
        keys=[ProvisioningKeyOut.of(key, now) for key in found.working],
        last_ended=None if found.last_ended is None else ProvisioningKeyOut.of(found.last_ended, now),
        last_called_at=found.last_called_at,
    )
