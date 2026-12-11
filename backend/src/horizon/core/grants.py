"""Signed tenant grants: how a worker learns, from a credential, which tenant a workflow acts for (ADR-0016).

The code that starts a workflow holds a verified `TenantContext` (a request's, or the ingestion gateway's). It
issues a grant, `{tenant_id, workflow_id, issued_at, expires_at}` authenticated with HMAC-SHA-256 by the key
service under the environment's grant key, and puts it in the workflow input. Before every activity, the
worker's interceptor (horizon.core.workflows.interceptor) checks the grant and only then binds a
`TenantContext`: workers are the third of the three places a context is minted (08 §4.1).

What a grant cannot do:
- Change tenant: the MAC covers every field, under a key the grant does not name (settings), behind a domain
  prefix that no other message signed by the key service uses.
- Drive another workflow: it names the one workflow id it was issued for, and that id names the tenant.
- Run twice: tenant workflows start with a reject-duplicate id policy, so one id is one execution.
- Live for ever: it expires, at most `MAX_TTL` after issue.

Verifying needs the key service (the MAC key never leaves it). Each worker remembers the grants it has
verified (bounded, successes only), so a workflow costs one key service call per worker, not one per activity;
the workflow id and the expiry are still checked every time.
"""

from __future__ import annotations

import base64
import binascii
import re
import time
import uuid
from collections import OrderedDict
from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import timedelta
from typing import TYPE_CHECKING

from horizon.core.errors import HorizonError
from horizon.core.platform.key_service import KeyService, key_service_from_settings
from horizon.core.tenancy import TenantContext

if TYPE_CHECKING:
    from horizon.core.settings import Settings

GRANT_VERSION = 1
DEFAULT_TTL = timedelta(hours=24)
MAX_TTL = timedelta(days=7)
CLOCK_SKEW = timedelta(seconds=60)  # between the issuing and the verifying host
CACHE_SIZE = 10_000
_DOMAIN = b"horizon/tenant-grant/v1\n"
_WORKFLOW_ID = re.compile(r"t-[0-9a-f-]{36}:[a-z][a-z0-9-]{0,31}:[A-Za-z0-9._-]{1,128}")
_MAC_BYTES = 32


class GrantRejected(HorizonError):
    """The grant is not valid for this workflow now. The message names the check, never a value."""

    code = "tenant_grant_rejected"


@dataclass(frozen=True, kw_only=True)
class TenantGrant:
    """A grant as it travels in workflow and activity inputs. Its fields are claims until `verify` passes."""

    version: int
    tenant_id: str
    workflow_id: str
    issued_at: int  # Unix seconds
    expires_at: int
    mac: str  # base64 of the HMAC-SHA-256

    def message(self) -> bytes:
        """The bytes the MAC covers: every field but the MAC, in a fixed order, behind the domain prefix."""
        fields = (self.version, self.tenant_id, self.workflow_id, self.issued_at, self.expires_at)
        return _DOMAIN + "\n".join(str(field) for field in fields).encode()


class TenantGrants:
    """Issues and verifies grants with the key service, under the environment's grant key `key_ref`."""

    def __init__(
        self,
        keys: KeyService,
        key_ref: str,
        *,
        clock: Callable[[], float] = time.time,
        cache_size: int = CACHE_SIZE,
    ) -> None:
        self._keys = keys
        self._key_ref = key_ref
        self._clock = clock
        self._cache_size = cache_size
        self._verified: OrderedDict[tuple[bytes, str], None] = OrderedDict()

    async def issue(self, context: TenantContext, workflow_id: str, ttl: timedelta = DEFAULT_TTL) -> TenantGrant:
        """A grant for `context`'s tenant, valid for the workflow `workflow_id` during `ttl`."""
        if not timedelta(0) < ttl <= MAX_TTL:
            raise ValueError("a grant lives more than 0 and at most MAX_TTL")
        tenant_id = str(context.tenant_id)
        if not _names_tenant(workflow_id, tenant_id):
            raise ValueError("a grant's workflow id names its tenant (horizon.core.workflows.conventions)")
        now = int(self._clock())
        unsigned = TenantGrant(
            version=GRANT_VERSION,
            tenant_id=tenant_id,
            workflow_id=workflow_id,
            issued_at=now,
            expires_at=now + int(ttl.total_seconds()),
            mac="",
        )
        mac = await self._keys.sign(self._key_ref, unsigned.message())
        return replace(unsigned, mac=base64.b64encode(mac).decode())

    async def verify(self, grant: object, *, workflow_id: str | None) -> TenantContext:
        """The tenant context of a valid grant for the running workflow `workflow_id`.

        Raises `GrantRejected` for anything else: another type, another version, another workflow, a workflow
        id of another tenant, an expired grant, one issued in the future or for too long, a wrong MAC. Raises
        `KeyServiceError` when the key service cannot answer, which is worth retrying. The cheap checks run
        first, so a wrong grant never costs a key service call.
        """
        if not isinstance(grant, TenantGrant) or not _well_formed(grant):
            raise GrantRejected("not a tenant grant")
        if grant.version != GRANT_VERSION:
            raise GrantRejected("unknown grant version")
        if workflow_id is None or grant.workflow_id != workflow_id:
            raise GrantRejected("the grant is for another workflow")
        if not _names_tenant(grant.workflow_id, grant.tenant_id):
            raise GrantRejected("the workflow id names another tenant")
        now = self._clock()
        skew = CLOCK_SKEW.total_seconds()
        if grant.issued_at > now + skew or grant.expires_at - grant.issued_at > MAX_TTL.total_seconds():
            raise GrantRejected("the grant's validity is out of bounds")
        if now >= grant.expires_at:
            raise GrantRejected("the grant has expired")
        await self._check_mac(grant)
        return TenantContext(uuid.UUID(grant.tenant_id))

    async def _check_mac(self, grant: TenantGrant) -> None:
        entry = (grant.message(), grant.mac)
        if entry in self._verified:
            self._verified.move_to_end(entry)
            return
        try:
            mac = base64.b64decode(grant.mac, validate=True)
        except (binascii.Error, ValueError):
            raise GrantRejected("the grant's MAC is not valid") from None
        if len(mac) != _MAC_BYTES or not await self._keys.verify(self._key_ref, grant.message(), mac):
            raise GrantRejected("the grant's MAC is not valid")
        self._verified[entry] = None
        if len(self._verified) > self._cache_size:
            self._verified.popitem(last=False)


def tenant_grants_from_settings(settings: Settings) -> TenantGrants | None:
    """Grants under `HORIZON_GRANT_KEY` with the configured key service; None when either is not configured,
    and then no tenant workflow can start or run: tenant work fails closed."""
    keys = key_service_from_settings(settings)
    if keys is None or settings.grant_key is None:
        return None
    return TenantGrants(keys, settings.grant_key)


def _names_tenant(workflow_id: str, tenant_id: str) -> bool:
    return workflow_id.startswith(f"t-{tenant_id}:")


def _well_formed(grant: TenantGrant) -> bool:
    """Exact types and shapes: a grant comes from a payload, and its message must have one reading only."""
    ints = (grant.version, grant.issued_at, grant.expires_at)
    if any(type(value) is not int for value in ints):
        return False
    if not all(isinstance(value, str) for value in (grant.tenant_id, grant.workflow_id, grant.mac)):
        return False
    try:
        canonical = str(uuid.UUID(grant.tenant_id))
    except ValueError:
        return False
    return canonical == grant.tenant_id and _WORKFLOW_ID.fullmatch(grant.workflow_id) is not None
