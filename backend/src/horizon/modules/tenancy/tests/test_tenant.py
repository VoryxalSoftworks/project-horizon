import pytest

from horizon.modules.tenancy import api
from horizon.modules.tenancy.domain.tenant import valid_name, valid_slug


@pytest.mark.parametrize("slug", ["acme", "acme-foods", "a1b", "a" * 40])
def test_a_valid_slug_is_accepted(slug: str) -> None:
    assert valid_slug(slug) == slug


@pytest.mark.parametrize("slug", ["", "ab", "a" * 41, "Acme", "1acme", "-acme", "acme_foods", "acme foods", "açme"])
def test_an_invalid_slug_is_refused(slug: str) -> None:
    with pytest.raises(api.InvalidSlug):
        valid_slug(slug)


def test_a_name_is_trimmed() -> None:
    assert valid_name("  Acme Foods ") == "Acme Foods"


@pytest.mark.parametrize("name", ["", "   ", "x" * 201])
def test_an_empty_or_long_name_is_refused(name: str) -> None:
    with pytest.raises(api.InvalidTenantName):
        valid_name(name)


def test_tenancy_errors_have_stable_codes() -> None:
    codes = {error.code for error in (api.InvalidSlug, api.InvalidTenantName, api.TenantSlugTaken, api.TenantNotFound)}
    assert codes == {"invalid_slug", "invalid_tenant_name", "tenant_slug_taken", "tenant_not_found"}
