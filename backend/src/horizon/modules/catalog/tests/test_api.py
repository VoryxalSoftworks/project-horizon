from horizon.core.errors import HorizonError
from horizon.modules.catalog import api
from horizon.modules.catalog.domain.errors import CatalogError


def test_module_exposes_its_public_interface() -> None:
    assert isinstance(api.__all__, list)


def test_module_errors_are_horizon_errors() -> None:
    assert issubclass(CatalogError, HorizonError)
    assert CatalogError.code == "catalog_error"
