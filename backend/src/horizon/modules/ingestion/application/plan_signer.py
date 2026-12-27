"""Signs the job plans of Bridge Agents with the environment's plan key (issue #507). Only the API holds one: the
gateway hands out plans that are already signed."""

from __future__ import annotations

import asyncio
import time
from datetime import datetime

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.serialization import load_der_public_key

from horizon.core.platform.key_service import KeyServiceError, MessageSigner, message_signer_from_settings
from horizon.core.settings import Settings
from horizon.modules.ingestion.domain.agent_plans import (
    MAX_DOCUMENT,
    AgentPlansUnavailable,
    SignedPlan,
    key_fingerprint,
    signed_bytes,
)

TIMEOUT = 5.0  # to sign: the caller waits inside a transaction, which holds a connection of the pool
KEY_TTL = 300.0  # seconds: after the key is replaced, how long this process may still show the old one's fingerprint


class PlanSigner:
    def __init__(self, signer: MessageSigner, key_ref: str) -> None:
        self._signer = signer
        self._key_ref = key_ref
        self._public_key: tuple[bytes, float] | None = None  # and when it was read

    async def fingerprint(self) -> str:
        """What an agent must know to trust a plan. Raises `AgentPlansUnavailable`. Ask before the transaction that
        signs: the key is then at hand in it."""
        return key_fingerprint(await self._public())

    async def sign(self, version: int, document: str, now: datetime) -> SignedPlan:
        """The signed plan, checked with the public key that goes with it: an agent would refuse a plan signed by
        another key or in another way, and nobody would know why. Raises `AgentPlansUnavailable`."""
        message = signed_bytes(document)
        if len(message) > MAX_DOCUMENT:
            raise AgentPlansUnavailable("the plan is too large")
        public_key = await self._public()
        try:
            async with asyncio.timeout(TIMEOUT):
                signature = await self._signer.sign_message(self._key_ref, message)
        except (KeyServiceError, TimeoutError):
            raise AgentPlansUnavailable("the key service did not sign the plan") from None
        if not _verifies(public_key, signature, message):
            public_key = await self._public(again=True)  # the key was replaced since it was read
            if not _verifies(public_key, signature, message):
                raise AgentPlansUnavailable("the plan's signature does not verify")
        return SignedPlan(version, document, signature, public_key, now)

    async def _public(self, *, again: bool = False) -> bytes:
        if self._public_key is not None and not again and time.monotonic() - self._public_key[1] < KEY_TTL:
            return self._public_key[0]
        try:
            async with asyncio.timeout(TIMEOUT):
                found = await self._signer.public_key(self._key_ref)
        except (KeyServiceError, TimeoutError):
            raise AgentPlansUnavailable("the key service did not answer the plan key") from None
        self._public_key = found, time.monotonic()
        return found


def _verifies(public_key: bytes, signature: bytes, message: bytes) -> bool:
    try:
        key = load_der_public_key(public_key)
        if not isinstance(key, ec.EllipticCurvePublicKey) or not isinstance(key.curve, ec.SECP256R1):
            return False
        key.verify(signature, message, ec.ECDSA(hashes.SHA256()))
    except (InvalidSignature, ValueError):
        return False
    return True


def plan_signer_from_settings(settings: Settings) -> PlanSigner | None:
    """None when no key service or no plan key is configured: then no source mapping can be approved."""
    signer = message_signer_from_settings(settings)
    if signer is None or settings.plan_key is None:
        return None
    return PlanSigner(signer, settings.plan_key)
