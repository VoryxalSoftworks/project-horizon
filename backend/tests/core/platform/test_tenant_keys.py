"""Creating a tenant's key (08 §6): the KMS calls and their order, and the local key service's stand-in."""

from __future__ import annotations

import asyncio
import json
import logging
import uuid
from collections.abc import Callable
from typing import TYPE_CHECKING, Any

import boto3
import pytest
from botocore.stub import Stubber
from temporalio.api.common.v1 import Payload
from temporalio.converter import WorkflowSerializationContext

from horizon.core.platform import key_service
from horizon.core.platform.aws_kms import AwsKmsTenantKeys
from horizon.core.platform.key_service import DataKey, KeyServiceError, key_service_from_settings, tenant_key_creator
from horizon.core.platform.local_keys import LocalKeyService, LocalTenantKeys
from horizon.core.settings import SettingsError, load_settings, refuse_job_credentials
from horizon.core.workflows.codec import TenantKeys, TenantPayloadCodec

if TYPE_CHECKING:
    from mypy_boto3_kms import KMSClient

TENANT = uuid.UUID("01a2a01d-3c5b-7ec2-8821-0a85b8d46d61")
PATTERN = "alias/horizon-dev-tenant-{tenant_id}"
ALIAS = PATTERN.replace("{tenant_id}", str(TENANT))
KEY, OTHER = "11111111-1111-4111-8111-111111111111", "22222222-2222-4222-8222-222222222222"
# As Terraform's `tenant_key_policy`: only the reference matters here.
POLICY = json.dumps(
    {"Statement": [{"Condition": {"StringEquals": {"kms:EncryptionContext:horizon:key_ref": PATTERN}}}]}
)
TAGS = [{"TagKey": "horizon:environment", "TagValue": "dev"}, {"TagKey": "horizon:tenant_id", "TagValue": str(TENANT)}]


def ensure(
    script: Callable[[Stubber], None], *, key_ref: str = ALIAS, tenant: uuid.UUID = TENANT, policy: str = POLICY
) -> None:
    """`ensure_key` against exactly the calls of `script`, in their order."""
    # Stubbed: no request leaves the test, so the credentials are placeholders.
    client: KMSClient = boto3.client("kms", region_name="sa-east-1", aws_access_key_id="x", aws_secret_access_key="x")  # noqa: S106
    with Stubber(client) as stub:
        script(stub)
        asyncio.run(AwsKmsTenantKeys(client, "dev", policy, wait=0).ensure_key(key_ref, tenant))
        stub.assert_no_pending_responses()


def missing(stub: Stubber) -> None:
    stub.add_client_error("describe_key", "NotFoundException", expected_params={"KeyId": ALIAS})


def existing(stub: Stubber, key: str = KEY, tags: list[dict[str, str]] = TAGS, **metadata: Any) -> None:  # noqa: ANN401
    described = {
        "KeyId": key,
        "KeyState": "Enabled",
        "KeySpec": "SYMMETRIC_DEFAULT",
        "KeyUsage": "ENCRYPT_DECRYPT",
        **metadata,
    }
    stub.add_response("describe_key", {"KeyMetadata": described}, {"KeyId": ALIAS})
    if not metadata:
        stub.add_response("list_resource_tags", {"Tags": tags, "Truncated": False}, {"KeyId": key})


def created(stub: Stubber) -> None:
    stub.add_response(
        "create_key",
        {"KeyMetadata": {"KeyId": KEY}},
        {
            "Description": "horizon dev tenant key",
            "KeySpec": "SYMMETRIC_DEFAULT",
            "KeyUsage": "ENCRYPT_DECRYPT",
            "Policy": POLICY.replace("{tenant_id}", str(TENANT)),
            "Tags": TAGS,
        },
    )


def rotated(stub: Stubber) -> None:
    stub.add_response("enable_key_rotation", {}, {"KeyId": KEY, "RotationPeriodInDays": 365})


def aliased(stub: Stubber) -> None:
    stub.add_response("create_alias", {}, {"AliasName": ALIAS, "TargetKeyId": KEY})


def test_a_new_tenants_key_gets_its_policy_tags_and_rotation_before_its_alias() -> None:
    def script(stub: Stubber) -> None:
        missing(stub)
        created(stub)
        rotated(stub)
        aliased(stub)

    ensure(script)


def test_a_tenant_with_a_key_gets_no_second_one() -> None:
    ensure(existing)


@pytest.mark.parametrize(
    "script",
    [
        lambda stub: existing(stub, KeyState="PendingDeletion"),
        lambda stub: existing(stub, KeyState="Disabled"),
        lambda stub: existing(stub, KeySpec="HMAC_256", KeyUsage="GENERATE_VERIFY_MAC"),
        lambda stub: existing(stub, tags=[TAGS[0], {"TagKey": "horizon:tenant_id", "TagValue": str(uuid.uuid4())}]),
        lambda stub: existing(stub, tags=[{"TagKey": "horizon:environment", "TagValue": "staging"}, TAGS[1]]),
        lambda stub: existing(stub, tags=[]),
    ],
    ids=["being deleted", "disabled", "another kind", "another tenant", "another environment", "untagged"],
)
def test_an_alias_of_anything_but_the_tenants_working_key_is_refused(script: Callable[[Stubber], None]) -> None:
    with pytest.raises(KeyServiceError, match="the tenant's alias names"):
        ensure(script)


def test_a_key_kms_does_not_find_yet_is_asked_for_again() -> None:
    def script(stub: Stubber) -> None:
        missing(stub)
        created(stub)
        stub.add_client_error("enable_key_rotation", "NotFoundException")
        rotated(stub)
        stub.add_client_error("create_alias", "NotFoundException")
        aliased(stub)

    ensure(script)


def unnamed(stub: Stubber, code: str) -> None:
    """A new key whose alias fails with `code`."""
    missing(stub)
    created(stub)
    rotated(stub)
    stub.add_client_error("create_alias", code)


def logged(caplog: pytest.LogCaptureFixture) -> list[str]:
    return [record.key_id for record in caplog.records if record.name == "horizon.keys"]  # type: ignore[attr-defined]


def test_a_key_left_without_its_alias_is_logged(caplog: pytest.LogCaptureFixture) -> None:
    def script(stub: Stubber) -> None:
        unnamed(stub, "LimitExceededException")
        missing(stub)

    with caplog.at_level(logging.WARNING, "horizon.keys"), pytest.raises(KeyServiceError, match="LimitExceeded"):
        ensure(script)
    assert logged(caplog) == [KEY]


def test_of_two_calls_at_once_the_alias_of_the_first_wins(caplog: pytest.LogCaptureFixture) -> None:
    def script(stub: Stubber) -> None:
        unnamed(stub, "AlreadyExistsException")
        existing(stub, OTHER)

    with caplog.at_level(logging.WARNING, "horizon.keys"):
        ensure(script)
    assert logged(caplog) == [KEY]  # this call's, not the one the alias names


@pytest.mark.parametrize("code", ["AlreadyExistsException", "RequestTimeout"])
def test_an_alias_whose_answer_was_lost_is_the_tenants_and_never_called_unused(
    caplog: pytest.LogCaptureFixture, code: str
) -> None:
    def script(stub: Stubber) -> None:
        unnamed(stub, code)
        existing(stub, KEY)

    with caplog.at_level(logging.WARNING, "horizon.keys"):
        ensure(script)
    assert logged(caplog) == []


def test_a_key_that_may_be_in_use_is_not_called_unused(caplog: pytest.LogCaptureFixture) -> None:
    def script(stub: Stubber) -> None:
        unnamed(stub, "InternalException")
        stub.add_client_error("describe_key", "InternalException")

    with caplog.at_level(logging.WARNING, "horizon.keys"), pytest.raises(KeyServiceError):
        ensure(script)
    assert [record.getMessage() for record in caplog.records] == [
        "a KMS key may be unused: check that no alias names it"
    ]


@pytest.mark.parametrize("operation", ["describe_key", "create_key"])
def test_an_outage_is_a_key_service_error_without_details(operation: str) -> None:
    def script(stub: Stubber) -> None:
        if operation == "create_key":
            missing(stub)
        stub.add_client_error(operation, "AccessDeniedException", "arn:aws:iam::1:role/x is not authorized")

    with pytest.raises(KeyServiceError, match="AccessDeniedException") as failed:
        ensure(script)
    assert "arn:" not in str(failed.value)


@pytest.mark.parametrize(
    ("key_ref", "policy", "why"),
    [
        ("alias/horizon-dev-tenant-x", POLICY, "holds the tenant's id"),
        (f"arn:aws:kms:sa-east-1:1:key/{TENANT}", POLICY, "named by an alias"),
        (f"alias/horizon-staging-tenant-{TENANT}", POLICY, "name different keys"),
    ],
)
def test_a_reference_the_runtimes_could_not_use_makes_no_key(key_ref: str, policy: str, why: str) -> None:
    with pytest.raises(KeyServiceError, match=why):
        ensure(lambda stub: None, key_ref=key_ref, policy=policy)


# ---- what the settings select ------------------------------------------------------------------------------ #


def test_the_local_key_service_provisions_a_tenant_whose_payloads_then_travel_encrypted() -> None:
    settings = load_settings()
    keys = key_service_from_settings(settings)
    assert keys is not None and settings.tenant_key_pattern is not None
    codec = TenantPayloadCodec(TenantKeys(keys, settings.tenant_key_pattern)).with_context(
        WorkflowSerializationContext(namespace="default", workflow_id=f"t-{TENANT}:sample:1")
    )

    async def scenario() -> tuple[Payload, Payload]:
        await tenant_key_creator(settings)(TENANT)
        [sealed] = await codec.encode([Payload(data=b"value")])
        [opened] = await codec.decode([sealed])
        return sealed, opened

    sealed, opened = asyncio.run(scenario())
    assert opened.data == b"value" and b"value" not in sealed.data


def test_the_local_key_service_is_asked_under_the_reference_the_codec_uses(monkeypatch: pytest.MonkeyPatch) -> None:
    asked: list[str] = []
    wrap = LocalKeyService.generate_data_key

    async def spy(self: LocalKeyService, key_ref: str) -> DataKey:
        asked.append(key_ref)
        return await wrap(self, key_ref)

    monkeypatch.setattr(LocalKeyService, "generate_data_key", spy)
    settings = load_settings()
    asyncio.run(tenant_key_creator(settings)(TENANT))

    keys = key_service_from_settings(settings)
    assert keys is not None and settings.tenant_key_pattern is not None
    assert asked == [TenantKeys(keys, settings.tenant_key_pattern).key_ref(str(TENANT))]


def test_the_local_key_service_refuses_another_tenants_reference() -> None:
    keys = LocalTenantKeys(LocalKeyService(bytes(32)))
    with pytest.raises(KeyServiceError, match="another tenant"):
        asyncio.run(keys.ensure_key(f"local-tenant-{uuid.uuid4()}", TENANT))


def test_a_key_service_that_hangs_ends_as_an_error(monkeypatch: pytest.MonkeyPatch) -> None:
    async def hang(self: LocalTenantKeys, key_ref: str, tenant_id: uuid.UUID) -> None:
        await asyncio.sleep(60)

    monkeypatch.setattr(LocalTenantKeys, "ensure_key", hang)
    monkeypatch.setattr(key_service, "KEY_TIMEOUT", 0.01)
    with pytest.raises(KeyServiceError, match="in time"):
        asyncio.run(tenant_key_creator(load_settings())(TENANT))


def test_sandbox_creates_tenants_without_a_key_until_it_has_a_key_service(
    deployed: None, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setenv("HORIZON_ENVIRONMENT", "sandbox")
    with caplog.at_level(logging.WARNING, "horizon.keys"):
        asyncio.run(tenant_key_creator(load_settings())(TENANT))
    assert "no key service" in caplog.text


def test_a_tenant_is_not_provisioned_without_a_key_service(deployed: None) -> None:
    with pytest.raises(SettingsError, match="HORIZON_TENANT_KEY_PATTERN"):
        tenant_key_creator(load_settings())


def test_kms_keys_need_their_policy(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HORIZON_KEY_SERVICE", "aws-kms")
    monkeypatch.setenv("HORIZON_KMS_REGION", "sa-east-1")
    monkeypatch.setenv("HORIZON_TENANT_KEY_PATTERN", PATTERN)
    with pytest.raises(SettingsError, match="HORIZON_TENANT_KEY_POLICY"):
        tenant_key_creator(load_settings())

    monkeypatch.setenv("HORIZON_TENANT_KEY_POLICY", POLICY)
    assert callable(tenant_key_creator(load_settings()))


@pytest.mark.parametrize("policy", ["not json", "[]", "{}", '{"Statement": []}'])
def test_a_policy_that_is_no_template_is_refused(monkeypatch: pytest.MonkeyPatch, policy: str) -> None:
    monkeypatch.setenv("HORIZON_TENANT_KEY_POLICY", policy)
    with pytest.raises(SettingsError, match="HORIZON_TENANT_KEY_POLICY"):
        load_settings()


def test_a_deployed_runtime_never_holds_the_policy_of_tenant_keys(
    deployed: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HORIZON_TENANT_KEY_POLICY", POLICY)
    with pytest.raises(SettingsError, match="for jobs and the provisioner only"):
        refuse_job_credentials(load_settings())
    refuse_job_credentials(load_settings(), creates_tenants=True)
