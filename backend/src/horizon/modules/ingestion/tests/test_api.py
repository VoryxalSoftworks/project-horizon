import inspect
import json

from fastapi import FastAPI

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
    app = FastAPI()
    app.include_router(router)
    operations = [op for path in app.openapi()["paths"].values() for op in path.values()]
    assert operations  # the routes of #188
    for operation in operations:  # the file goes to the lake by URL: no route takes a file, a form or raw bytes
        assert set(operation.get("requestBody", {}).get("content", {})) <= {"application/json"}
    assert '"format": "binary"' not in json.dumps(app.openapi())
    parameters = inspect.signature(api.request_upload).parameters
    assert {"filename", "content_type", "size"} <= set(parameters)
    assert not any("body" in name or "data" in name or "file" == name for name in parameters)
    assert {"upload_id", "url", "headers", "expires_at"} == set(api.UploadTicket.__dataclass_fields__)
