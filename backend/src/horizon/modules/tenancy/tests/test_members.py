"""The members' domain and their request bodies (issue #77), with no database."""

from __future__ import annotations

from typing import get_args

import pytest

from horizon.core.permissions import ROLES
from horizon.modules.tenancy.domain.members import normal_email
from horizon.modules.tenancy.http.members import Role


def test_the_roles_the_api_takes_are_the_permission_matrixs() -> None:
    assert set(get_args(Role)) == ROLES


def test_an_address_is_kept_as_the_identity_provider_keeps_it() -> None:
    assert normal_email("Ana.Souza+x@Example.TEST") == "ana.souza+x@example.test"


@pytest.mark.parametrize("email", ["ana", "ana@", "@example.test", "ana@example", "a b@example.test", "a@b.test\n"])
def test_what_is_no_address_is_refused(email: str) -> None:
    with pytest.raises(ValueError, match="not an e-mail address"):
        normal_email(email)
