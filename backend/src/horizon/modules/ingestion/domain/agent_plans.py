"""Job plans: what a Bridge Agent may run, signed for it (issue #507, 03-integrations §3.4).

Pure: no I/O. A plan lists the approved mappings of one agent. The API signs it when a tenant admin approves or pauses a
mapping, with a key that the ingestion gateway cannot use, so a gateway that is taken over can hand out an old plan and
never a new one. What the signature covers names the tenant, the agent and a version that only goes up:

- `document` is JSON, and the signature is of those exact bytes after `DOMAIN`, so that no other signed message is ever
  read as a plan;
- an agent takes a plan only for its own tenant and id, and never one older than the last it took;
- the public key comes with the plan and is worth nothing by itself: its fingerprint reaches the agent in the enrolment
  code, which a tenant admin copies from the API.
"""

from __future__ import annotations

import base64
import hashlib
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from uuid import UUID

from horizon.modules.ingestion.domain.errors import IngestionError
from horizon.modules.ingestion.domain.source_mappings import SourceMapping, canonical_json

FORMAT = 1
DOMAIN = b"horizon/agent-plan/v1\n"
MAX_DOCUMENT = 900_000  # bytes: 50 mappings of the largest size. An agent reads an answer of up to 4 MiB


class AgentPlanNotFound(IngestionError):
    """No mapping of the agent was ever approved."""

    code = "agent_plan_not_found"
    status = 404
    title = "No job plan"


class AgentPlansUnavailable(IngestionError):
    """The plan's key cannot be used here or now. Nothing changed; ask again."""

    code = "agent_plans_unavailable"
    status = 503
    title = "Job plans unavailable"


@dataclass(frozen=True, slots=True)
class PlannedJob:
    mapping_id: UUID
    version: int
    approval: int  # goes up with each approval: the same version approved again accepts what the agent held back
    mapping: SourceMapping


@dataclass(frozen=True, slots=True)
class SignedPlan:
    version: int
    document: str
    signature: bytes  # ECDSA P-256 over the SHA-256 of `signed_bytes(document)`, DER
    public_key: bytes  # DER (SubjectPublicKeyInfo)
    signed_at: datetime


def next_version(last: int | None, now: datetime) -> int:
    """Later than `last`. It follows the clock, so that it still goes up after the database is restored from a backup:
    agents refuse a version below the last they saw."""
    return max(int(now.astimezone(UTC).timestamp()), 0 if last is None else last + 1)


def plan_document(tenant_id: UUID, agent_id: UUID, version: int, now: datetime, jobs: Sequence[PlannedJob]) -> str:
    content = {
        "format": FORMAT,
        "tenant_id": str(tenant_id),
        "agent_id": str(agent_id),
        "version": version,
        "issued_at": now.astimezone(UTC).isoformat(timespec="seconds"),
        "jobs": [
            {
                "mapping_id": str(job.mapping_id),
                "version": job.version,
                "approval": job.approval,
                "mapping": job.mapping.as_dict(),
            }
            for job in sorted(jobs, key=lambda one: one.mapping_id)
        ],
    }
    return canonical_json(content).decode()


def signed_bytes(document: str) -> bytes:
    return DOMAIN + document.encode()


def key_fingerprint(public_key: bytes) -> str:
    """The SHA-256 of the DER public key in lowercase base32, 52 characters: short enough to copy in a code."""
    return base64.b32encode(hashlib.sha256(public_key).digest()).decode().rstrip("=").lower()
