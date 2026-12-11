from horizon.core.errors import HorizonError
from horizon.modules.tenancy import api
from horizon.modules.tenancy.domain.errors import TenancyError


def test_module_exposes_its_public_interface() -> None:
    assert isinstance(api.__all__, list)


def test_module_errors_are_horizon_errors() -> None:
    assert issubclass(TenancyError, HorizonError)
    assert TenancyError.code == "tenancy_error"
