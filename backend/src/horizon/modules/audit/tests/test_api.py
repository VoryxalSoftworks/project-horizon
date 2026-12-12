from horizon.core.errors import HorizonError
from horizon.modules.audit import api
from horizon.modules.audit.domain.errors import AuditError


def test_module_exposes_its_public_interface() -> None:
    assert isinstance(api.__all__, list)


def test_module_errors_are_horizon_errors() -> None:
    assert issubclass(AuditError, HorizonError)
    assert AuditError.code == "audit_error"
