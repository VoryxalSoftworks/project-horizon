"""The running services are the versions pinned in infra/docker/compose.yaml, both after `make up` and in the CI
`integration` job. Run `make up` first, then `uv run --directory backend pytest -m integration`."""

import asyncio
import re
from pathlib import Path

import asyncpg
import httpx
import pytest
import redis

from horizon.core.settings import load_settings

pytestmark = [pytest.mark.integration, pytest.mark.usefixtures("database_roles")]  # API role

COMPOSE = Path(__file__).resolve().parents[3] / "infra/docker/compose.yaml"
CLICKHOUSE_URL = "http://127.0.0.1:8123"  # compose.yaml; the backend has no ClickHouse settings yet
CLICKHOUSE_AUTH = ("horizon", "horizon")  # compose.yaml local defaults (HORIZON_CH_USER / HORIZON_CH_PASSWORD)


def pinned(repo: str) -> str:
    """Leading version of the compose tag for `repo`: `16.16` from `postgres:16.16@sha256:…`."""
    m = re.search(rf"^\s*image:\s*{re.escape(repo)}:v?(\d+(?:\.\d+)*)", COMPOSE.read_text(encoding="utf-8"), re.M)
    assert m, f"{repo} is not pinned in {COMPOSE.name}"
    return m.group(1)


async def _postgres_version() -> str:
    settings = load_settings()
    assert settings.pg_password is not None
    conn = await asyncpg.connect(
        host=settings.pg_host,
        port=settings.pg_port,
        user=settings.pg_user,
        password=settings.pg_password.get_secret_value(),
        database=settings.pg_database,
    )
    try:
        return str(await conn.fetchval("SHOW server_version"))
    finally:
        await conn.close()


def test_postgres_version() -> None:
    assert asyncio.run(_postgres_version()).split()[0] == pinned("postgres")


def test_clickhouse_version() -> None:
    response = httpx.get(CLICKHOUSE_URL, params={"query": "SELECT version()"}, auth=CLICKHOUSE_AUTH, timeout=5)
    response.raise_for_status()
    assert response.text.strip() == pinned("clickhouse/clickhouse-server")


def test_valkey_version() -> None:
    settings = load_settings()
    assert settings.cache_url is not None
    client = redis.Redis.from_url(settings.cache_url.get_secret_value())
    try:
        info = client.info("server")
    finally:
        client.close()
    assert info["valkey_version"] == pinned("valkey/valkey")


def test_minio_is_live() -> None:
    # MinIO reports its release only through the admin API; compose pins it by digest instead.
    settings = load_settings()
    assert settings.s3_endpoint is not None
    assert httpx.get(f"{settings.s3_endpoint}/minio/health/live", timeout=5).status_code == 200
