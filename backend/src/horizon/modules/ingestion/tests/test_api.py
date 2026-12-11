import inspect

from horizon.core.errors import HorizonError
from horizon.modules.ingestion import api
from horizon.modules.ingestion.domain.errors import IngestionError
from horizon.modules.ingestion.http.router import router


def test_module_exposes_its_public_interface() -> None:
    assert isinstance(api.__all__, list)


def test_module_errors_are_horizon_errors() -> None:
    assert issubclass(IngestionError, HorizonError)
    assert IngestionError.code == "ingestion_error"


def test_request_upload_returns_a_url_and_no_api_route_receives_bytes() -> None:
    assert router.routes == []  # routes come with authenticated requests (#11), and none will take the file
    parameters = inspect.signature(api.request_upload).parameters
    assert {"filename", "content_type", "size"} <= set(parameters)
    assert not any("body" in name or "data" in name or "file" == name for name in parameters)
    assert {"upload_id", "url", "headers", "expires_at"} == set(api.UploadTicket.__dataclass_fields__)
