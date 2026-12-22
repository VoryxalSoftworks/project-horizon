from horizon.core.errors import HorizonError
from horizon.modules.billing import api
from horizon.modules.billing.domain.errors import BillingError


def test_module_exposes_its_public_interface() -> None:
    assert "record_daily_usage" in api.__all__
    assert "check_limit" in api.__all__


def test_module_errors_are_horizon_errors() -> None:
    assert issubclass(BillingError, HorizonError)
    assert BillingError.code == "billing_error"
