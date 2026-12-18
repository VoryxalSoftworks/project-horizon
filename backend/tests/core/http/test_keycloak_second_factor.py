"""The second factor of local accounts, federated users, and the mail the realm sends, against the local Keycloak
with the realm of infra/keycloak (08-multi-tenancy-and-security §2).

Every local account gives OTP or a WebAuthn key at each sign-in and enrols OTP at the first one; a user of a
tenant's identity provider gives that provider's sign-in only. A password reset by mail never skips the second
factor. Users, organizations and identity providers are synthetic and new per test; mail is read from Mailpit."""

from __future__ import annotations

import base64
import json
import secrets
import uuid
from collections.abc import Iterator
from dataclasses import replace
from typing import Any

import pytest
from keycloak_support import (
    Admin,
    Browser,
    Mailbox,
    asks_for_otp,
    asks_for_security_key,
    asks_to_set_up_otp,
    browser_login,
    realm_file,
)

pytestmark = pytest.mark.integration


@pytest.fixture(scope="module")
def admin() -> Iterator[Admin]:
    keycloak = Admin()
    keycloak.ensure_realm()
    yield keycloak
    keycloak.close()


@pytest.fixture
def mailbox() -> Iterator[Mailbox]:
    mail = Mailbox()
    yield mail
    mail.close()


def claims(token: str) -> dict[str, Any]:
    payload = token.split(".")[1]
    return dict(json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4))))


@pytest.mark.parametrize("role", ["viewer", "demand-planner", "tenant-admin"])
def test_every_local_user_enrols_a_second_factor_at_first_sign_in(admin: Admin, role: str) -> None:
    user = admin.tenant_user(roles=(role,), second_factor=None)

    blocked = browser_login(user)
    enrolled = browser_login(user, set_up_otp=True)

    assert blocked.tokens is None and asks_to_set_up_otp(blocked.page)  # no token before a second factor
    assert enrolled.tokens is not None and enrolled.otp_secret is not None
    assert "otp" in admin.credential_types(user)


def test_a_local_user_with_a_second_factor_is_asked_for_it_every_time(admin: Admin) -> None:
    user = admin.tenant_user()

    with Browser() as browser:
        without_code = browser.sign_in(user, answer_otp=False)
    with_code = browser_login(user)

    assert without_code.tokens is None and asks_for_otp(without_code.page)
    assert with_code.tokens is not None


def test_a_local_user_with_a_security_key_is_asked_for_the_key(admin: Admin) -> None:
    user = admin.tenant_user(second_factor="security key")

    result = browser_login(user)

    assert result.tokens is None and asks_for_security_key(result.page)
    assert not asks_for_otp(result.page) and not asks_to_set_up_otp(result.page)


def test_a_federated_user_signs_in_without_a_second_factor(admin: Admin) -> None:
    tenant = uuid.uuid4()
    organization = admin.organization(tenant)
    alias = admin.identity_provider(organization)
    federated = admin.customer_user(organization, tenant)
    hint = {"kc_idp_hint": alias}

    with Browser() as first_browser:
        first = first_browser.sign_in(federated, scope="openid organization", parameters=hint)
    with Browser() as later_browser:
        later = later_browser.sign_in(federated, scope="openid organization", parameters=hint)
    broker_user = admin.broker_user(alias, federated)

    for result in (first, later):
        assert result.tokens is not None, result.page  # the provider's sign-in only: no OTP, no enrolment
        token = claims(result.tokens["access_token"])
        assert token["idp"] == alias  # tells a federated sign-in from a local one
        assert [each["tenant_id"] for each in token["tenant_organizations"].values()] == [[str(tenant)]]
    assert broker_user is not None
    assert admin.credential_types(replace(federated, id=broker_user)) == []  # no password and no OTP of ours


def test_an_identity_provider_cannot_take_over_a_local_account_with_its_e_mail(admin: Admin, mailbox: Mailbox) -> None:
    tenant = uuid.uuid4()
    organization = admin.organization(tenant)
    alias = admin.identity_provider(organization)
    local = admin.user(organization, tenant_id=tenant)  # with OTP
    federated = admin.customer_user(organization, tenant, email=local.email)  # the provider asserts that e-mail

    with Browser() as browser:
        result = browser.sign_in(federated, scope="openid organization", parameters={"kc_idp_hint": alias})

    assert result.tokens is None  # no account linked by e-mail: its second factor would be skipped from then on
    assert "Add to existing account" not in result.page
    assert admin.get(f"/users/{local.id}/federated-identity") == []
    assert admin.broker_user(alias, federated) is None
    with pytest.raises(AssertionError, match="no mail"):
        mailbox.link_to(local.email, wait=2)  # nor a linking mail to its owner


def test_a_local_sign_in_carries_no_identity_provider(admin: Admin) -> None:
    result = browser_login(admin.tenant_user())

    assert result.tokens is not None and "idp" not in claims(result.tokens["access_token"])


def test_a_password_reset_by_mail_still_asks_for_the_second_factor(admin: Admin, mailbox: Mailbox) -> None:
    user = admin.tenant_user()
    new_password = f"{user.password}-new"

    with Browser() as browser:
        browser.ask_for_password_reset(user)
        without_code = browser.follow_mail_link(
            mailbox.link_to(user.email), user, new_password=new_password, answer_otp=False
        )
    with Browser() as browser:
        browser.ask_for_password_reset(user)
        browser.follow_mail_link(mailbox.link_to(user.email, after=1), user, new_password=new_password)
    old = browser_login(user)
    new = browser_login(replace(user, password=new_password))

    assert asks_for_otp(without_code) and 'name="password-new"' not in without_code  # a mailbox alone is not enough
    assert old.tokens is None and new.tokens is not None
    assert "otp" in admin.credential_types(user)  # the reset kept the second factor


@pytest.mark.parametrize("who", ["not enrolled", "federated"])
def test_a_mailbox_alone_resets_no_account_without_a_second_factor(admin: Admin, mailbox: Mailbox, who: str) -> None:
    tenant = uuid.uuid4()
    organization = admin.organization(tenant)
    if who == "federated":  # a password of ours would be a way in that skips the provider's MFA
        alias = admin.identity_provider(organization)
        federated = admin.customer_user(organization, tenant)
        with Browser() as browser:
            assert browser.sign_in(federated, parameters={"kc_idp_hint": alias}).tokens is not None
        broker_user = admin.broker_user(alias, federated)
        assert broker_user is not None
        user = replace(federated, id=broker_user)
    else:
        user = admin.user(organization, tenant_id=tenant, second_factor=None)

    with Browser() as browser:
        browser.ask_for_password_reset(user)
        page = browser.follow_mail_link(mailbox.link_to(user.email), user, new_password=secrets.token_urlsafe(18))

    assert 'name="password-new"' not in page and 'name="totpSecret"' not in page
    assert "password" not in admin.credential_types(user) or who == "not enrolled"
    assert "otp" not in admin.credential_types(user)


def test_a_local_user_with_an_unverified_address_gets_a_verification_mail(admin: Admin, mailbox: Mailbox) -> None:
    tenant = uuid.uuid4()
    user = admin.user(admin.organization(tenant), tenant_id=tenant, email_verified=False)

    with Browser() as browser:
        blocked = browser.sign_in(user)
        browser.follow_mail_link(mailbox.link_to(user.email), user)
    after = browser_login(user)

    assert blocked.tokens is None
    assert after.tokens is not None


def test_the_realm_sends_mail_through_the_environments_smtp(admin: Admin) -> None:
    expected = realm_file()["smtpServer"]
    smtp = admin.realm()["smtpServer"]

    assert isinstance(smtp, dict)
    assert (smtp["host"], smtp["port"], smtp["from"]) == (expected["host"], expected["port"], expected["from"])
