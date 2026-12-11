from horizon.core.errors import HorizonError
from horizon.modules.ingestion import api
from horizon.modules.ingestion.domain.errors import IngestionError


def test_module_exposes_its_public_interface() -> None:
    assert isinstance(api.__all__, list)


def test_module_errors_are_horizon_errors() -> None:
    assert issubclass(IngestionError, HorizonError)
    assert IngestionError.code == "ingestion_error"
