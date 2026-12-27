"""Signed tenant grants: how a worker learns, from a credential, which tenant a workflow acts for (ADR-0016).

The code that starts a workflow holds a verified `TenantContext` (a request's, or the ingestion gateway's). It
issues a grant, `{tenant_id, workflow_id, issued_at, expires_at}` authenticated with HMAC-SHA-256 by the key
service under the environment's grant key, and puts it in the workflow input. Before every activity, the
worker's interceptor (horizon.core.workflows.interceptor) checks the grant and only then binds a
`TenantContext`: workers are the third of the three places a context is minted (08 §4.1).

What a grant cannot do:
- Change tenant: the MAC covers every field, under a key the grant does not name (settings), behind a domain
  prefix that no other message signed by the key service uses.
- Drive another workflow: it names the one workflow id it was issued for; that id names the tenant and the
  workflow type (`t-<tenant>:<kind>:<key>`, `kind` = the type), and activities check both.
- Live for ever: it expires, at most `MAX_TTL` after issue.

What it does not stop on its own: a principal allowed to start workflows in the namespace who copies a grant
from a workflow's history can start that same workflow id again (the reject-duplicate policy is the honest
starter's, not the server's) with other input. The worker stops that: a grant drives only the first run chain
that used it (horizon.core.workflows.runs).

Verifying needs the key service (the MAC key never leaves it). Each worker remembers the grants it has
verified (bounded, successes only, for `CACHE_TTL` so a disabled key takes effect), and concurrent checks of
one grant share one call: a workflow costs about one key service call per worker per hour, not one per
activity. The workflow id, type and expiry are still checked every time. Activities reach any worker, so each
worker remembers every active workflow's grant: `CACHE_SIZE` entries of about 200 bytes (a digest and a time)
cover 100 000 active workflows in about 20 MB; past that, the oldest are checked with the key service again.

Each verification is a `grants.verify` span: outcome, the failed check (a fixed reason, never a value) and
whether the key service was asked, so rejections and key service load show without logging grants.
"""

from __future__ import annotations

import asyncio
import base64
import binascii
import hashlib
import re
import time
import uuid
from collections import OrderedDict
from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import timedelta
from typing import TYPE_CHECKING

from opentelemetry import trace

from horizon.core.errors import HorizonError
from horizon.core.platform.key_service import KeyService, key_service_from_settings
from horizon.core.tenancy import TenantContext

if TYPE_CHECKING:
    from horizon.core.settings import Settings

GRANT_VERSION = 1
DEFAULT_TTL = timedelta(hours=24)
MAX_TTL = timedelta(days=7)
MIN_TTL = timedelta(minutes=1)
CACHE_TTL = timedelta(hours=1)  # a verified grant is checked with the key service again after this
CLOCK_SKEW = timedelta(seconds=60)  # between the issuing and the verifying host
CACHE_SIZE = 100_000
_DOMAIN = b"horizon/tenant-grant/v1\n"
_WORKFLOW_ID = re.compile(r"t-[0-9a-f-]{36}:[a-z][a-z0-9-]{0,31}:[A-Za-z0-9._-]{1,128}")
_MAC_BYTES = 32
_tracer = trace.get_tracer(__name__)


class GrantRejected(HorizonError):
    """The grant is not valid for this workflow now. The message names the check, never a value."""

    code = "tenant_grant_rejected"
    status = 403
    title = "Tenant grant rejected"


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
        # Keyed by a digest of the whole grant (message and MAC), so one entry never stands for another grant.
        self._verified: OrderedDict[bytes, float] = OrderedDict()  # digest → when it was verified
        self._checking: dict[bytes, asyncio.Future[None]] = {}  # checks in flight

    async def issue(self, context: TenantContext, workflow_id: str, ttl: timedelta = DEFAULT_TTL) -> TenantGrant:
        """A grant for `context`'s tenant, valid for the workflow `workflow_id` during `ttl`."""
        if not MIN_TTL <= ttl <= MAX_TTL:
            raise ValueError("a grant lives between MIN_TTL and MAX_TTL")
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
        if len(mac) != _MAC_BYTES:
            raise ValueError("the key service's MAC is not HMAC-SHA-256")
        return replace(unsigned, mac=base64.b64encode(mac).decode())

    async def check_key(self) -> None:
        """Ask the key service about the grant key once, so a missing, disabled or forbidden key stops a worker
        at start instead of failing every activity. Raises `KeyServiceError`."""
        await self._keys.verify(self._key_ref, _DOMAIN + b"probe", bytes(_MAC_BYTES))

    async def check_issuing(self) -> None:
        """Make one MAC, of a message that is no grant, so a key that this process may not issue with stops it at
        start. An issuer may not ask what `check_key` does: it only makes MACs. Raises `KeyServiceError`."""
        await self._keys.sign(self._key_ref, _DOMAIN + b"probe")

    async def verify(
        self, grant: object, *, workflow_id: str | None, workflow_type: str | None = None
    ) -> TenantContext:
        """The tenant context of a valid grant for the running workflow `workflow_id` of type `workflow_type`.

        Raises `GrantRejected` for anything else: another type, another version, another workflow, a workflow
        id of another tenant or another workflow type, an expired grant, one issued in the future or for too
        long, a wrong MAC. Raises
        `KeyServiceError` when the key service cannot answer, which is worth retrying. The cheap checks run
        first, so a wrong grant never costs a key service call.
        """
        with _tracer.start_as_current_span("grants.verify") as span:
            try:
                context = await self._verify(grant, workflow_id, workflow_type, span)
            except GrantRejected as exc:
                span.set_attributes({"grants.outcome": "rejected", "grants.reason": str(exc)})
                raise
            span.set_attribute("grants.outcome", "accepted")
            return context

    async def _verify(
        self, grant: object, workflow_id: str | None, workflow_type: str | None, span: trace.Span
    ) -> TenantContext:
        if not isinstance(grant, TenantGrant) or not _well_formed(grant):
            raise GrantRejected("not a tenant grant")
        if grant.version != GRANT_VERSION:
            raise GrantRejected("unknown grant version")
        if workflow_id is None or grant.workflow_id != workflow_id:
            raise GrantRejected("the grant is for another workflow")
        if not _names_tenant(grant.workflow_id, grant.tenant_id):
            raise GrantRejected("the workflow id names another tenant")
        if workflow_type is not None and grant.workflow_id.split(":")[1] != workflow_type:
            raise GrantRejected("the grant is for another workflow type")
        now = self._clock()
        skew = CLOCK_SKEW.total_seconds()
        if grant.issued_at > now + skew or grant.expires_at - grant.issued_at > MAX_TTL.total_seconds():
            raise GrantRejected("the grant's validity is out of bounds")
        if now >= grant.expires_at:
            raise GrantRejected("the grant has expired")
        span.set_attribute("grants.key_service", await self._check_mac(grant))
        return TenantContext(uuid.UUID(grant.tenant_id))

    async def _check_mac(self, grant: TenantGrant) -> bool:
        """Whether this call waited on the key service (False: the grant was remembered)."""
        entry = hashlib.sha256(grant.message() + b"\0" + grant.mac.encode()).digest()
        verified_at = self._verified.get(entry)
        if verified_at is not None and self._clock() - verified_at < CACHE_TTL.total_seconds():
            self._verified.move_to_end(entry)
            return False
        # Single flight: a fan-out of activities on a new grant makes one key service call, not one each. The
        # call is its own task, shielded, so a cancelled activity never cancels the others' check.
        checking = self._checking.get(entry)
        if checking is None:
            checking = asyncio.ensure_future(self._ask_key_service(grant))
            self._checking[entry] = checking
            checking.add_done_callback(lambda done: self._settle(entry, done))
        await asyncio.shield(checking)
        return True

    def _settle(self, entry: bytes, done: asyncio.Future[None]) -> None:
        del self._checking[entry]
        if done.cancelled() or done.exception() is not None:
            return  # failures are never remembered
        self._verified[entry] = self._clock()
        self._verified.move_to_end(entry)
        if len(self._verified) > self._cache_size:
            self._verified.popitem(last=False)

    async def _ask_key_service(self, grant: TenantGrant) -> None:
        try:
            mac = base64.b64decode(grant.mac, validate=True)
        except (binascii.Error, ValueError):
            raise GrantRejected("the grant's MAC is not valid") from None
        if len(mac) != _MAC_BYTES or not await self._keys.verify(self._key_ref, grant.message(), mac):
            raise GrantRejected("the grant's MAC is not valid")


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
