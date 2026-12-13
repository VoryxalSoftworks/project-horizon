from horizon.core.errors import HorizonError
from horizon.modules.identity import api
from horizon.modules.identity.domain.errors import IdentityError


def test_module_exposes_its_public_interface() -> None:
    assert isinstance(api.__all__, list)


def test_module_errors_are_horizon_errors() -> None:
    assert issubclass(IdentityError, HorizonError)
    assert IdentityError.code == "identity_error"
