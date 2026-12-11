"""The database URL that the API and the migrations share."""

import pytest

from horizon.core.database import database_url
from horizon.core.settings import load_settings


def test_url_comes_from_horizon_pg_settings(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HORIZON_ENVIRONMENT", "dev")
    monkeypatch.setenv("HORIZON_PG_HOST", "db.internal")
    monkeypatch.setenv("HORIZON_PG_PORT", "6432")
    monkeypatch.setenv("HORIZON_PG_DATABASE", "horizon_dev")
    monkeypatch.setenv("HORIZON_PG_USER", "migrator")
    monkeypatch.setenv("HORIZON_PG_PASSWORD", "s3cret-value")

    url = database_url(load_settings())

    assert (url.drivername, url.host, url.port, url.database, url.username, url.password) == (
        "postgresql+asyncpg",
        "db.internal",
        6432,
        "horizon_dev",
        "migrator",
        "s3cret-value",
    )
    assert "s3cret-value" not in str(url)
