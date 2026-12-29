"""What a key may be given (issue #399)."""

from __future__ import annotations

import typing
from datetime import UTC, datetime
from uuid import uuid4

import pytest

from horizon.core.permissions import MATRIX, TENANT_ADMIN, Permission
from horizon.modules.identity.domain.keys import (
    GRANTABLE,
    MAX_DAYS,
    PROVISIONING,
    InvalidApiKey,
    KeyInfo,
    NewKey,
    check_days,
    check_name,
    check_permissions,
)
from horizon.modules.identity.http.router import ApiKeyIn

HELD = MATRIX[TENANT_ADMIN]


def test_a_key_holds_only_what_can_be_granted_and_its_maker_holds() -> None:
    assert check_permissions([Permission.DATA_READ], HELD) == {Permission.DATA_READ}
    assert check_permissions(GRANTABLE, HELD) == GRANTABLE
    for asked in (set(), {Permission.API_KEYS_MANAGE}, {Permission.DATA_READ, Permission.USERS_MANAGE}):
        with pytest.raises(InvalidApiKey):
            check_permissions(asked, HELD)
    with pytest.raises(InvalidApiKey):
        check_permissions([Permission.DATA_INGEST], frozenset({Permission.DATA_READ}))


def test_the_route_offers_exactly_what_can_be_granted() -> None:
    [offered] = typing.get_args(ApiKeyIn.model_fields["permissions"].annotation)

    assert set(typing.get_args(offered)) == GRANTABLE | PROVISIONING


def test_a_provisioning_key_holds_nothing_else_and_takes_who_manages_users_and_sign_in() -> None:
    admin = frozenset({Permission.API_KEYS_MANAGE, Permission.USERS_MANAGE, Permission.SSO_MANAGE, *GRANTABLE})
    assert check_permissions([Permission.SCIM_PROVISION], admin) == PROVISIONING
    with pytest.raises(InvalidApiKey):
        check_permissions([Permission.SCIM_PROVISION, Permission.DATA_READ], admin)
    for missing in (Permission.USERS_MANAGE, Permission.SSO_MANAGE):
        with pytest.raises(InvalidApiKey):
            check_permissions([Permission.SCIM_PROVISION], admin - {missing})


def test_a_key_lasts_at_most_a_year_and_has_a_name() -> None:
    assert (check_days(1), check_days(MAX_DAYS), check_name(" erp ")) == (1, 365, "erp")
    for days in (0, -1, MAX_DAYS + 1):
        with pytest.raises(InvalidApiKey):
            check_days(days)
    for name in ("", "  ", "x" * 129):
        with pytest.raises(InvalidApiKey):
            check_name(name)


def test_a_new_key_does_not_print_its_text() -> None:
    now = datetime.now(UTC)
    info = KeyInfo(uuid4(), "erp", GRANTABLE, "user-1", now, now, None)

    assert "hzk_secret" not in repr(NewKey(info, "hzk_secret"))
