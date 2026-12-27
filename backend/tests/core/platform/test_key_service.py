from __future__ import annotations

import asyncio
import base64
import hashlib
import os
from typing import TYPE_CHECKING

import boto3
import pytest
from botocore.stub import Stubber

from horizon.core.platform.key_service import DataKey, KeyServiceError, key_service_from_settings
from horizon.core.platform.local_keys import LocalKeyService
from horizon.core.settings import SettingsError, load_settings

if TYPE_CHECKING:
    from mypy_boto3_kms import KMSClient

KEY_A = os.urandom(32)
KEY_B = os.urandom(32)


def _kms_client() -> KMSClient:
    # Stubbed: no request leaves the test, so the credentials are placeholders.
    return boto3.client("kms", region_name="sa-east-1", aws_access_key_id="x", aws_secret_access_key="x")  # noqa: S106


def test_local_key_service_round_trips_a_data_key() -> None:
    keys = LocalKeyService(KEY_A)

    data_key = asyncio.run(keys.generate_data_key("tenant-1"))

    assert len(data_key.plaintext) == 32
    assert data_key.plaintext not in data_key.wrapped
    assert asyncio.run(keys.decrypt_data_key("tenant-1", data_key.wrapped)) == data_key.plaintext


def test_every_data_key_is_new() -> None:
    keys = LocalKeyService(KEY_A)

    first, second = (asyncio.run(keys.generate_data_key("tenant-1")) for _ in range(2))

    assert first.plaintext != second.plaintext
    assert first.wrapped != second.wrapped


def test_a_wrapped_key_fails_under_another_key() -> None:
    wrapped = asyncio.run(LocalKeyService(KEY_A).generate_data_key("tenant-1")).wrapped

    with pytest.raises(KeyServiceError):
        asyncio.run(LocalKeyService(KEY_B).decrypt_data_key("tenant-1", wrapped))


def test_a_wrapped_key_fails_for_another_key_ref() -> None:
    # The key reference is bound to the wrapped key: one tenant's data key never unwraps as another's.
    keys = LocalKeyService(KEY_A)
    wrapped = asyncio.run(keys.generate_data_key("tenant-1")).wrapped

    with pytest.raises(KeyServiceError):
        asyncio.run(keys.decrypt_data_key("tenant-2", wrapped))


def test_a_tampered_wrapped_key_fails() -> None:
    keys = LocalKeyService(KEY_A)
    wrapped = bytearray(asyncio.run(keys.generate_data_key("tenant-1")).wrapped)
    wrapped[-1] ^= 1

    with pytest.raises(KeyServiceError):
        asyncio.run(keys.decrypt_data_key("tenant-1", bytes(wrapped)))


def test_a_data_key_never_shows_its_plaintext() -> None:
    data_key = asyncio.run(LocalKeyService(KEY_A).generate_data_key("tenant-1"))

    assert data_key.plaintext.hex() not in repr(data_key)
    assert str(data_key.plaintext) not in repr(data_key)


def test_the_local_key_must_be_32_bytes() -> None:
    with pytest.raises(ValueError, match="32 bytes"):
        LocalKeyService(os.urandom(16))


def test_aws_kms_adapter_calls_generate_and_decrypt() -> None:
    from horizon.core.platform.aws_kms import AwsKmsKeyService

    client = _kms_client()
    plaintext, blob = os.urandom(32), b"wrapped-by-kms"
    context = {"horizon:key_ref": "alias/horizon/tenant-1"}
    with Stubber(client) as stub:
        stub.add_response(
            "generate_data_key",
            {"Plaintext": plaintext, "CiphertextBlob": blob, "KeyId": "arn:aws:kms:sa-east-1:1:key/k"},
            {"KeyId": "alias/horizon/tenant-1", "KeySpec": "AES_256", "EncryptionContext": context},
        )
        stub.add_response(
            "decrypt",
            {"Plaintext": plaintext, "KeyId": "arn:aws:kms:sa-east-1:1:key/k"},
            {"KeyId": "alias/horizon/tenant-1", "CiphertextBlob": blob, "EncryptionContext": context},
        )
        keys = AwsKmsKeyService(client)

        assert asyncio.run(keys.generate_data_key("alias/horizon/tenant-1")) == DataKey(plaintext, blob)
        assert asyncio.run(keys.decrypt_data_key("alias/horizon/tenant-1", blob)) == plaintext
        stub.assert_no_pending_responses()


def test_aws_kms_errors_become_key_service_errors() -> None:
    from horizon.core.platform.aws_kms import AwsKmsKeyService

    client = _kms_client()
    with Stubber(client) as stub:
        stub.add_client_error("decrypt", service_error_code="InvalidCiphertextException")
        with pytest.raises(KeyServiceError):
            asyncio.run(AwsKmsKeyService(client).decrypt_data_key("alias/horizon/tenant-1", b"x"))


def test_local_environments_get_the_local_key_service() -> None:
    assert isinstance(key_service_from_settings(load_settings()), LocalKeyService)


def test_the_setting_selects_the_aws_adapter(monkeypatch: pytest.MonkeyPatch) -> None:
    from horizon.core.platform.aws_kms import AwsKmsKeyService

    monkeypatch.setenv("HORIZON_KEY_SERVICE", "aws-kms")
    monkeypatch.setenv("HORIZON_KMS_REGION", "sa-east-1")

    assert isinstance(key_service_from_settings(load_settings()), AwsKmsKeyService)


def test_a_deployed_environment_without_a_key_service_has_none(deployed: None) -> None:
    assert key_service_from_settings(load_settings()) is None


def test_the_local_key_service_is_refused_outside_local_environments(
    deployed: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    secret = base64.b64encode(KEY_A).decode()
    monkeypatch.setenv("HORIZON_KEY_SERVICE", "local")
    monkeypatch.setenv("HORIZON_LOCAL_KEY", secret)

    with pytest.raises(SettingsError) as error:
        load_settings()

    assert "HORIZON_KEY_SERVICE" in str(error.value)
    assert secret not in str(error.value)


def test_a_malformed_local_key_is_rejected_without_echoing_it(monkeypatch: pytest.MonkeyPatch) -> None:
    too_short = base64.b64encode(os.urandom(9)).decode()
    monkeypatch.setenv("HORIZON_LOCAL_KEY", too_short)

    with pytest.raises(SettingsError) as error:
        load_settings()

    assert "HORIZON_LOCAL_KEY" in str(error.value)
    assert too_short not in str(error.value)


def test_local_macs_verify_and_bind_the_key_reference() -> None:
    keys = LocalKeyService(KEY_A)
    mac = asyncio.run(keys.sign("grants", b"message"))

    assert len(mac) == 32
    assert asyncio.run(keys.verify("grants", b"message", mac))
    assert not asyncio.run(keys.verify("grants", b"messagE", mac))
    assert not asyncio.run(keys.verify("other", b"message", mac))
    assert not asyncio.run(LocalKeyService(KEY_B).verify("grants", b"message", mac))
    assert not asyncio.run(keys.verify("grants", b"message", mac[:-1]))


def test_the_local_mac_key_is_not_the_wrapping_key() -> None:
    import hashlib
    import hmac

    keys = LocalKeyService(KEY_A)
    raw = hmac.new(KEY_A, (6).to_bytes(2, "big") + b"grants" + b"message", hashlib.sha256).digest()

    assert asyncio.run(keys.sign("grants", b"message")) != raw


def test_local_macs_refuse_long_messages_like_kms() -> None:
    keys = LocalKeyService(KEY_A)
    with pytest.raises(KeyServiceError):
        asyncio.run(keys.sign("grants", b"x" * 4097))
    assert not asyncio.run(keys.verify("grants", b"x" * 4097, b"\0" * 32))


def test_kms_macs_use_hmac_sha_256() -> None:
    from horizon.core.platform.aws_kms import AwsKmsKeyService

    client = _kms_client()
    with Stubber(client) as stub:
        stub.add_response(
            "generate_mac",
            {"Mac": b"m" * 32, "KeyId": "k", "MacAlgorithm": "HMAC_SHA_256"},
            {"KeyId": "alias/grants", "Message": b"msg", "MacAlgorithm": "HMAC_SHA_256"},
        )
        stub.add_response(
            "verify_mac",
            {"KeyId": "k", "MacValid": True, "MacAlgorithm": "HMAC_SHA_256"},
            {"KeyId": "alias/grants", "Message": b"msg", "Mac": b"m" * 32, "MacAlgorithm": "HMAC_SHA_256"},
        )
        stub.add_client_error("verify_mac", service_error_code="KMSInvalidMacException", http_status_code=400)
        stub.add_client_error("verify_mac", service_error_code="ThrottlingException", http_status_code=400)
        keys = AwsKmsKeyService(client)

        assert asyncio.run(keys.sign("alias/grants", b"msg")) == b"m" * 32
        assert asyncio.run(keys.verify("alias/grants", b"msg", b"m" * 32)) is True
        assert asyncio.run(keys.verify("alias/grants", b"msg", b"x" * 32)) is False  # wrong MAC: a plain no
        with pytest.raises(KeyServiceError):  # an outage is not a "no": the caller retries
            asyncio.run(keys.verify("alias/grants", b"msg", b"m" * 32))


def test_kms_signs_the_digest_with_ecdsa() -> None:
    from horizon.core.platform.aws_kms import AwsKmsKeyService

    client = _kms_client()
    message = b"x" * 10_000  # longer than KMS takes as a message
    with Stubber(client) as stub:
        stub.add_response(
            "sign",
            {"Signature": b"signature", "KeyId": "k", "SigningAlgorithm": "ECDSA_SHA_256"},
            {
                "KeyId": "alias/plans",
                "Message": hashlib.sha256(message).digest(),
                "MessageType": "DIGEST",
                "SigningAlgorithm": "ECDSA_SHA_256",
            },
        )
        stub.add_response("get_public_key", {"PublicKey": b"der", "KeyId": "k"}, {"KeyId": "alias/plans"})
        stub.add_client_error("sign", "DisabledException")
        service = AwsKmsKeyService(client)

        assert asyncio.run(service.sign_message("alias/plans", message)) == b"signature"
        assert asyncio.run(service.public_key("alias/plans")) == b"der"
        with pytest.raises(KeyServiceError):
            asyncio.run(service.sign_message("alias/plans", message))
        stub.assert_no_pending_responses()
