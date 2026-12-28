"""The signature of a job plan, and the example that the agent's Go tests read too (issue #507)."""

from __future__ import annotations

import asyncio
import base64
import json
from datetime import UTC, datetime
from pathlib import Path
from uuid import UUID

import pytest
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.serialization import load_der_public_key

from horizon.core.canonical.contracts import CONTRACTS
from horizon.core.platform.key_service import KeyServiceError
from horizon.core.platform.local_keys import LocalKeyService
from horizon.modules.ingestion.application import plan_signer
from horizon.modules.ingestion.application.plan_signer import PlanSigner
from horizon.modules.ingestion.domain.agent_plans import (
    AgentPlansUnavailable,
    PlannedJob,
    SignedPlan,
    key_fingerprint,
    plan_document,
    signed_bytes,
)
from horizon.modules.ingestion.domain.agents import AgentRefused, EnrolmentCode
from horizon.modules.ingestion.tests.test_source_mappings import ITEMS, SALES, STOCK, parsed

# One plan signed by the local key service. `apps/bridge-agent/internal/plan` verifies and reads the same file, so the
# two sides cannot come apart. Written again with `write_example` when the format changes.
AGENT_APP = Path(__file__).resolve().parents[6] / "apps/bridge-agent"
EXAMPLE = AGENT_APP / "internal/plan/testdata/plan.json"
KEYS = LocalKeyService(b"horizon-local-key-not-a-secret!!")
TENANT, AGENT = UUID("11111111-1111-4111-8111-111111111111"), UUID("22222222-2222-4222-8222-222222222222")
NOW = datetime(2026, 12, 26, 12, 0, tzinfo=UTC)
JOBS = [
    PlannedJob(UUID(int=number), 3, 2, parsed(content)) for number, content in enumerate((SALES, STOCK, ITEMS), start=1)
]


def signed(document: str, version: int = 1_798_286_400) -> SignedPlan:
    return asyncio.run(PlanSigner(KEYS, "local-agent-plans").sign(version, document, NOW))


def example_document() -> str:
    return plan_document(TENANT, AGENT, 1_798_286_400, NOW, JOBS)


def write_example() -> None:
    plan = signed(example_document())
    content = {
        "fingerprint": key_fingerprint(plan.public_key),
        "plan": {
            "version": plan.version,
            "document": plan.document,
            "signature": base64.b64encode(plan.signature).decode(),
            "public_key": base64.b64encode(plan.public_key).decode(),
        },
    }
    EXAMPLE.write_text(json.dumps(content, indent=2, ensure_ascii=False) + "\n", encoding="utf-8", newline="\n")


def verify(plan: SignedPlan, message: bytes) -> None:
    key = load_der_public_key(plan.public_key)
    assert isinstance(key, ec.EllipticCurvePublicKey)
    key.verify(plan.signature, message, ec.ECDSA(hashes.SHA256()))


def test_the_agent_knows_which_canonical_columns_are_dates_and_numbers() -> None:
    known = json.loads((AGENT_APP / "internal/source/testdata/columns.json").read_text(encoding="utf-8"))
    columns = [one for contract in CONTRACTS.values() for one in contract.columns]

    assert known["date"] == sorted({one.name for one in columns if one.type == "date"})
    assert known["number"] == sorted({one.name for one in columns if one.type in ("float64", "int64")})
    text = {one.name for one in columns if one.type == "string"}
    assert text.isdisjoint([*known["date"], *known["number"]])


def test_the_example_of_the_agents_tests_is_what_the_api_signs() -> None:
    content = json.loads(EXAMPLE.read_text(encoding="utf-8"))
    plan = content["plan"]

    assert plan["document"] == example_document()
    stored = SignedPlan(
        plan["version"],
        plan["document"],
        base64.b64decode(plan["signature"]),
        base64.b64decode(plan["public_key"]),
        NOW,
    )
    verify(stored, signed_bytes(plan["document"]))
    assert content["fingerprint"] == key_fingerprint(stored.public_key)


def test_the_signature_covers_the_domain_and_every_byte() -> None:
    plan = signed(example_document())

    verify(plan, signed_bytes(plan.document))
    for message in (plan.document.encode(), signed_bytes(plan.document + " "), signed_bytes(plan.document[:-1])):
        with pytest.raises(InvalidSignature):
            verify(plan, message)


def test_a_document_names_its_tenant_agent_and_version_and_no_credential() -> None:
    content = json.loads(example_document())

    assert (content["format"], content["tenant_id"], content["agent_id"]) == (1, str(TENANT), str(AGENT))
    assert content["version"] == 1_798_286_400
    assert set(content) == {"format", "tenant_id", "agent_id", "version", "issued_at", "jobs"}
    assert [set(job) for job in content["jobs"]] == [{"mapping_id", "version", "approval", "mapping"}] * 3


def test_each_key_reference_has_its_own_key() -> None:
    async def keys() -> tuple[bytes, bytes, bytes]:
        other = LocalKeyService(b"another-local-key-not-a-secret!!")
        return await KEYS.public_key("a"), await KEYS.public_key("b"), await other.public_key("a")

    assert len(set(asyncio.run(keys()))) == 3


class Broken:
    """A key service whose alias was moved to another key, or that does not answer."""

    def __init__(self) -> None:
        self.ref = "old"
        self.signs: str | None = None
        self.down = False

    async def sign_message(self, key_ref: str, message: bytes) -> bytes:
        if self.down:
            raise KeyServiceError("down")
        return await KEYS.sign_message(self.signs or self.ref, message)

    async def public_key(self, key_ref: str) -> bytes:
        return await KEYS.public_key(self.ref)


def test_a_plan_that_would_not_verify_is_never_given_out(monkeypatch: pytest.MonkeyPatch) -> None:
    async def scenario() -> None:
        service = Broken()
        signer = PlanSigner(service, "alias")
        await signer.sign(1, "{}", NOW)
        service.ref = "new"
        plan = await signer.sign(2, "{}", NOW)  # signed by the new key: not sent with the old one
        verify(plan, signed_bytes("{}"))
        assert await signer.fingerprint() == key_fingerprint(plan.public_key)
        service.ref = "newer"
        assert await signer.fingerprint() == key_fingerprint(plan.public_key)  # for some minutes
        monkeypatch.setattr(plan_signer, "KEY_TTL", 0.0)
        assert await signer.fingerprint() != key_fingerprint(plan.public_key)
        service.signs = "other"
        with pytest.raises(AgentPlansUnavailable):  # signed by a key that is not the one it shows
            await signer.sign(3, "{}", NOW)
        service.down = True
        with pytest.raises(AgentPlansUnavailable):
            await signer.sign(3, "{}", NOW)

    asyncio.run(scenario())


def test_an_enrolment_code_may_carry_what_is_for_the_agent() -> None:
    code = f"{TENANT}.{'a' * 32}"
    fingerprint = key_fingerprint(b"a key")

    assert EnrolmentCode.parse(f"{code}.{AGENT.hex}.{fingerprint}") == EnrolmentCode.parse(code)
    for wrong in (f"{code}.", f"{code}.{fingerprint}", f"{code}.{AGENT.hex}.", f"{code}.{AGENT.hex}.{fingerprint}.x"):
        with pytest.raises(AgentRefused):
            EnrolmentCode.parse(wrong)
