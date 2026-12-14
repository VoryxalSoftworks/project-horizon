"""The tenant-keyed payload codec (horizon.core.workflows.codec), with the local key service. The Temporal dev
server cases are in tests/integration/test_temporal_local_stack.py."""

from __future__ import annotations

import asyncio
import os
import uuid

import pytest
from temporalio.api.common.v1 import Payload
from temporalio.converter import ActivitySerializationContext, DataConverter, WorkflowSerializationContext

from horizon.core.platform.key_service import DataKey, KeyServiceError
from horizon.core.platform.local_keys import LocalKeyService
from horizon.core.workflows.codec import (
    DATA_KEY,
    DATA_KEY_TTL,
    ENCODING,
    MAX_MESSAGES,
    TENANT,
    PayloadRejected,
    TenantKeys,
    TenantPayloadCodec,
    tenant_of,
)

ACME, GLOBEX = str(uuid.uuid4()), str(uuid.uuid4())
PATTERN = "local-tenant-{tenant_id}"


class CountingKeys(LocalKeyService):
    def __init__(self) -> None:
        super().__init__(os.urandom(32))
        self.generated = 0
        self.unwrapped = 0

    async def generate_data_key(self, key_ref: str) -> DataKey:
        self.generated += 1
        await asyncio.sleep(0.001)
        return await super().generate_data_key(key_ref)

    async def decrypt_data_key(self, key_ref: str, wrapped: bytes) -> bytes:
        self.unwrapped += 1
        await asyncio.sleep(0.001)
        return await super().decrypt_data_key(key_ref, wrapped)


def codec(keys: TenantKeys, tenant: str | None) -> TenantPayloadCodec:
    workflow_id = f"t-{tenant}:sample:run-1" if tenant else "no-tenant"
    return TenantPayloadCodec(keys).with_context(
        WorkflowSerializationContext(namespace="default", workflow_id=workflow_id)
    )


def plain(text: str = "the secret input") -> Payload:
    return Payload(metadata={"encoding": b"json/plain"}, data=f'"{text}"'.encode())


def test_a_payload_round_trips_as_ciphertext() -> None:
    keys = TenantKeys(CountingKeys(), PATTERN)

    async def scenario() -> tuple[Payload, Payload]:
        (sealed,) = await codec(keys, ACME).encode([plain()])
        (opened,) = await codec(keys, ACME).decode([sealed])
        return sealed, opened

    sealed, opened = asyncio.run(scenario())

    assert opened == plain()
    assert b"secret" not in sealed.SerializeToString()
    assert sealed.metadata["encoding"] == ENCODING and sealed.metadata[TENANT] == ACME.encode()


def test_an_activity_context_names_the_workflow_tenant() -> None:
    keys = TenantKeys(CountingKeys(), PATTERN)
    context = ActivitySerializationContext(
        namespace="default",
        activity_id="1",
        activity_type="sample.greet",
        activity_task_queue="q",
        workflow_id=f"t-{ACME}:sample:run-1",
        workflow_type="sample",
        is_local=False,
    )

    (sealed,) = asyncio.run(TenantPayloadCodec(keys).with_context(context).encode([plain()]))

    assert sealed.metadata[TENANT] == ACME.encode()


def test_nothing_is_sent_or_read_outside_a_tenant_workflow() -> None:
    keys = TenantKeys(CountingKeys(), PATTERN)
    (sealed,) = asyncio.run(codec(keys, ACME).encode([plain()]))
    for unbound in (TenantPayloadCodec(keys), codec(keys, None)):
        with pytest.raises(PayloadRejected):
            asyncio.run(unbound.encode([plain()]))
        with pytest.raises(PayloadRejected):
            asyncio.run(unbound.decode([sealed]))


def test_a_data_key_is_renewed_before_its_message_limit() -> None:
    service = CountingKeys()
    keys = TenantKeys(service, PATTERN)

    async def scenario() -> None:
        await codec(keys, ACME).encode([plain()])
        (await keys.sealing(ACME, 0)).used = MAX_MESSAGES - 1
        await codec(keys, ACME).encode([plain()])  # the last message the key may seal
        assert service.generated == 1
        await codec(keys, ACME).encode([plain(), plain()])  # past the limit: a new key

    asyncio.run(scenario())

    assert service.generated == 2


def test_another_tenants_payload_is_refused_before_any_key_is_asked() -> None:
    service = CountingKeys()
    keys = TenantKeys(service, PATTERN)
    (sealed,) = asyncio.run(codec(keys, ACME).encode([plain()]))

    with pytest.raises(PayloadRejected, match="another tenant"):
        asyncio.run(codec(TenantKeys(service, PATTERN), GLOBEX).decode([sealed]))
    assert service.unwrapped == 0


def test_a_payload_relabelled_for_another_tenant_does_not_decrypt() -> None:
    service = CountingKeys()
    (sealed,) = asyncio.run(codec(TenantKeys(service, PATTERN), ACME).encode([plain()]))
    relabelled = Payload(metadata={**sealed.metadata, TENANT: GLOBEX.encode()}, data=sealed.data)

    # The data key is wrapped under acme's key: globex's key does not unwrap it.
    with pytest.raises(KeyServiceError):
        asyncio.run(codec(TenantKeys(service, PATTERN), GLOBEX).decode([relabelled]))


def test_another_tenants_data_key_does_not_decrypt() -> None:
    service = CountingKeys()
    keys = TenantKeys(service, PATTERN)
    (mine,) = asyncio.run(codec(keys, ACME).encode([plain()]))
    (theirs,) = asyncio.run(codec(keys, GLOBEX).encode([plain()]))
    swapped = Payload(metadata={**mine.metadata, DATA_KEY: theirs.metadata[DATA_KEY]}, data=mine.data)

    with pytest.raises(KeyServiceError):
        asyncio.run(codec(TenantKeys(service, PATTERN), ACME).decode([swapped]))


@pytest.mark.parametrize("where", ["nonce", "ciphertext", "tag"])
def test_a_tampered_payload_is_refused(where: str) -> None:
    keys = TenantKeys(CountingKeys(), PATTERN)
    (sealed,) = asyncio.run(codec(keys, ACME).encode([plain()]))
    at = {"nonce": 2, "ciphertext": 14, "tag": len(sealed.data) - 1}[where]
    data = bytearray(sealed.data)
    data[at] ^= 1

    with pytest.raises(PayloadRejected, match="does not decrypt"):
        asyncio.run(codec(keys, ACME).decode([Payload(metadata=sealed.metadata, data=bytes(data))]))


@pytest.mark.parametrize(
    "metadata",
    [
        {"encoding": b"json/plain"},
        {"encoding": ENCODING},
        {"encoding": ENCODING, TENANT: b"not-a-tenant"},
        {"encoding": ENCODING, TENANT: ACME.upper().encode()},
    ],
)
def test_a_plain_or_malformed_payload_is_refused(metadata: dict[str, bytes]) -> None:
    keys = TenantKeys(CountingKeys(), PATTERN)
    with pytest.raises(PayloadRejected):
        asyncio.run(codec(keys, ACME).decode([Payload(metadata=metadata, data=b'"x"')]))


def test_a_tenant_costs_one_key_service_call_per_direction() -> None:
    service = CountingKeys()
    starter, worker = TenantKeys(service, PATTERN), TenantKeys(service, PATTERN)

    async def scenario() -> None:
        sealed = await asyncio.gather(*(codec(starter, ACME).encode([plain(str(n))]) for n in range(100)))
        await asyncio.gather(*(codec(worker, ACME).decode(batch) for batch in sealed))

    asyncio.run(scenario())

    assert (service.generated, service.unwrapped) == (1, 1)


def test_data_keys_are_renewed_after_their_time() -> None:
    service = CountingKeys()
    now = [0.0]
    keys = TenantKeys(service, PATTERN, clock=lambda: now[0])

    async def scenario() -> None:
        await codec(keys, ACME).encode([plain()])
        now[0] = DATA_KEY_TTL.total_seconds()
        await codec(keys, ACME).encode([plain()])

    asyncio.run(scenario())

    assert service.generated == 2


def test_the_caches_are_bounded() -> None:
    service = CountingKeys()
    keys = TenantKeys(service, PATTERN, cache_size=2)
    tenants = [str(uuid.uuid4()) for _ in range(3)]

    async def scenario() -> None:
        for tenant in [*tenants, tenants[0]]:
            await codec(keys, tenant).encode([plain()])

    asyncio.run(scenario())

    assert service.generated == 4  # the oldest tenant's key was dropped


def test_a_failed_key_call_is_not_remembered() -> None:
    class Flaky(CountingKeys):
        async def generate_data_key(self, key_ref: str) -> DataKey:
            if self.generated == 0:
                self.generated += 1
                raise KeyServiceError("down")
            return await super().generate_data_key(key_ref)

    keys = TenantKeys(Flaky(), PATTERN)
    with pytest.raises(KeyServiceError):
        asyncio.run(codec(keys, ACME).encode([plain()]))
    asyncio.run(codec(keys, ACME).encode([plain()]))


@pytest.mark.parametrize("pattern", ["local-tenant", "{tenant_id}-{tenant_id}", "x-{tenant_id}-{other}"])
def test_the_key_pattern_names_the_tenant_once(pattern: str) -> None:
    with pytest.raises(ValueError, match="pattern"):
        TenantKeys(CountingKeys(), pattern)


def test_the_tenant_comes_from_the_workflow_id() -> None:
    assert tenant_of(f"t-{ACME}:sample:run-1") == ACME
    assert tenant_of(f"t-{ACME.upper()}:sample:run-1") is None
    assert tenant_of("sample:run-1") is None
    assert tenant_of(None) is None


def test_the_sdk_applies_the_codec_with_the_workflow_context() -> None:
    keys = TenantKeys(CountingKeys(), PATTERN)
    converter = DataConverter(payload_codec=TenantPayloadCodec(keys))
    context = WorkflowSerializationContext(namespace="default", workflow_id=f"t-{ACME}:sample:run-1")

    async def scenario() -> list[object]:
        bound = converter.with_context(context)
        sealed = await bound.encode(["the secret input"])
        assert b"secret" not in sealed[0].SerializeToString()
        return await bound.decode(sealed, [str])

    assert asyncio.run(scenario()) == ["the secret input"]
