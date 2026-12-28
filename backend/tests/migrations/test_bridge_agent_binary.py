"""The Bridge Agent's real binary against the real gateway (issue #34): built from `apps/bridge-agent`, it enrols with
a code a tenant admin made, sends a file the tenant maps once, and its running loop reports in. Rotation is
covered against this gateway by `test_agent_enrolment` and inside the agent by its Go tests. The gateway serves on a
local port behind `tools/devedge`, which ends TLS and forwards the client certificate as the edge does.

Needs Go; skipped without it. Run `make up` first, then `pytest -m integration`."""

from __future__ import annotations

import asyncio
import os
import shutil
import socket
import sys
import uuid
from pathlib import Path
from typing import Any

import pytest
import uvicorn
from pydantic import SecretStr
from sqlalchemy import text
from temporalio.worker import Worker
from test_agent_enrolment import created
from test_ingestion import SD2_MAPPING, grants, new_tenant, runtime

from horizon.core.db_roles import ADMIN, API, INGEST, WORKER
from horizon.core.settings import load_settings
from horizon.core.temporal import connect
from horizon.core.tenancy import TenantContext
from horizon.core.workflows.interceptor import TenantGrantInterceptor
from horizon.core.workflows.runs import GrantRuns
from horizon.modules.audit import api as audit
from horizon.modules.ingestion import api as ingestion
from horizon.modules.ingestion.application import source_mappings
from horizon.modules.ingestion.tests.test_source_mappings import SALES, parsed
from horizon_gateway.app import create_app

AGENT_SOURCE = Path(__file__).resolve().parents[3] / "apps" / "bridge-agent"
GO = shutil.which("go")
EXE = ".exe" if sys.platform == "win32" else ""

_SIGNER = ingestion.plan_signer_from_settings(load_settings())
assert _SIGNER is not None  # the local defaults have a plan key
SIGNER = _SIGNER

pytestmark = [
    pytest.mark.integration,
    pytest.mark.usefixtures("local_lake"),
    pytest.mark.skipif(GO is None, reason="Go is not installed"),
]


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


async def go(*args: str, cwd: Path = AGENT_SOURCE, env: dict[str, str] | None = None) -> tuple[int, str]:
    process = await asyncio.create_subprocess_exec(
        *args,
        cwd=cwd,
        env={**os.environ, **(env or {})},
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.STDOUT,
    )
    out, _ = await process.communicate()
    return process.returncode or 0, out.decode(errors="replace")


@pytest.fixture(scope="module")
def binaries(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """`horizon-agent` (version 1.0.0) and `devedge`, built once."""
    out = tmp_path_factory.mktemp("bin")

    async def build() -> None:
        assert GO is not None
        flags = "-X main.version=1.0.0"
        for target, package in (("horizon-agent", "./cmd/horizon-agent"), ("devedge", "./tools/devedge")):
            code, log = await go(GO, "build", "-ldflags", flags, "-o", str(out / f"{target}{EXE}"), package)
            assert code == 0, log

    asyncio.run(build())
    return out


def test_the_agent_enrols_sends_a_file_and_reports_in(
    migrated: str, sd2: bytes, tenants: list[TenantContext], binaries: Path, tmp_path: Path
) -> None:
    async def main() -> None:
        acme = await new_tenant(tenants, "acme")
        new = await created(acme)
        edge_port, gateway_port = free_port(), free_port()
        edge = await asyncio.create_subprocess_exec(
            str(binaries / f"devedge{EXE}"),
            "-dir",
            str(tmp_path),
            "-listen",
            f"127.0.0.1:{edge_port}",
            "-upstream",
            f"http://127.0.0.1:{gateway_port}",
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.DEVNULL,
        )
        try:
            for _ in range(100):
                if (tmp_path / "edge.crt").exists():
                    break
                await asyncio.sleep(0.1)
            settings = load_settings(local_database_role=INGEST).model_copy(
                update={
                    "gateway_agent_ca": (tmp_path / "agent-ca.crt").read_text(),
                    "gateway_agent_ca_key": SecretStr((tmp_path / "agent-ca.key").read_text()),
                }
            )
            await with_gateway(settings, gateway_port, scenario(acme, new, binaries, tmp_path, edge_port, sd2))
        finally:
            edge.terminate()
            await edge.wait()

    asyncio.run(main())


async def with_gateway(settings: Any, port: int, scenario: Any) -> None:  # noqa: ANN401
    """The real gateway on a local port, with an ingest worker for its queue, while `scenario` runs."""
    app = create_app(settings)
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning", lifespan="on"))
    client = await connect(load_settings())
    async with runtime(WORKER) as (work, storage):
        resources = {"unit_of_work": work, "storage": storage, "clickhouse": None, "identities": None}
        activities = ingestion.worker_activities(type("R", (), resources)())
        async with Worker(
            client,
            task_queue=ingestion.INGEST_TASK_QUEUE,
            workflows=list(ingestion.WORKFLOWS),
            activities=list(activities),
            interceptors=[TenantGrantInterceptor(grants(), GrantRuns.in_postgres(work))],
        ):
            serving = asyncio.create_task(server.serve())
            try:
                while not server.started:
                    await asyncio.sleep(0.05)
                await scenario
            finally:
                server.should_exit = True
                await serving


async def scenario(
    acme: TenantContext, new: ingestion.NewAgent, binaries: Path, tmp_path: Path, edge_port: int, sd2: bytes
) -> None:
    agent = str(binaries / f"horizon-agent{EXE}")
    data = tmp_path / "agent"
    gateway = f"https://127.0.0.1:{edge_port}"
    common = ["--data", str(data)]

    code, log = await go(
        agent, "enrol", *common, "--gateway", gateway, "--ca-bundle", str(tmp_path / "edge.crt"),
        env={"HORIZON_AGENT_CODE": f"{new.code}.{new.agent.id.hex}.{await SIGNER.fingerprint()}"},
    )  # fmt: skip
    assert code == 0, log
    async with runtime(INGEST) as (work, _), work.transaction(acme) as conn:
        agent_row = (
            await conn.execute(text("SELECT status FROM ingestion.agents WHERE id = :id"), {"id": new.agent.id})
        ).scalar_one()
    assert agent_row == "active"

    # The plan that the API signs is one the binary takes, and shows to the customer's IT.
    code, log = await go(agent, "plan", *common)
    assert code == 0 and "no job was approved" in log, log
    admin_user = audit.Actor.user("a")
    async with runtime(API) as (work, _):
        async with work.transaction(acme) as conn:
            mapping = await source_mappings.create_mapping_in(
                conn, acme, agent_id=new.agent.id, name="sales", mapping=parsed(SALES), actor=admin_user
            )
        await source_mappings.approve_version(work, SIGNER, acme, mapping.id, 1, actor=admin_user)
    code, log = await go(agent, "plan", *common)
    assert code == 0, log
    assert f'{mapping.id} version 1: "demand_history" from dbo.SD2010 in erp, columns D2_COD, D2_EMISSAO' in log, log

    extract = tmp_path / "SD2.csv"
    extract.write_bytes(sd2)
    code, log = await go(agent, "upload", *common, "--dataset", "demand_history", str(extract))
    assert code == 1 and "mapping_not_found" in log, log  # the tenant has not mapped these columns yet
    async with runtime(ADMIN) as (admin, _), admin.engine.connect() as conn:
        upload_id = (
            await conn.execute(
                text("SELECT id FROM ingestion.uploads WHERE tenant_id = :t ORDER BY created_at DESC LIMIT 1"),
                {"t": acme.tenant_id},
            )
        ).scalar_one()
    async with runtime(API) as (work, _):  # the tenant's admin maps the columns once, in the app
        await ingestion.save_mapping(work, acme, uuid.UUID(str(upload_id)), SD2_MAPPING, actor=audit.Actor.user("a"))

    code, log = await go(agent, "upload", *common, "--dataset", "demand_history", str(extract))
    assert code == 0, log
    assert "committed" in log and f"{sd2.count(b'\n') - 1} rows, 0 problems" in log, log

    # The gateway is away: a file that goes in parts waits on disk, and the running agent sends it once it is back.
    large = tmp_path / "SD2-large.csv"
    header, rows = sd2.split(b"\n", 1)
    large.write_bytes(header + b"\n" + rows * (17 * 1024 * 1024 // len(rows) + 1))
    settings = data / "agent.json"
    known = settings.read_text()
    settings.write_text(known.replace(gateway, f"https://127.0.0.1:{free_port()}"))
    code, log = await go(agent, "upload", *common, "--dataset", "demand_history", str(large))
    assert code == 0 and "kept" in log, log
    assert len(list((data / "queue").iterdir())) == 1
    settings.write_text(known)

    process = await asyncio.create_subprocess_exec(
        agent, "run", *common, stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.PIPE
    )
    try:
        for _ in range(300):
            await asyncio.sleep(0.2)
            async with runtime(INGEST) as (work, _), work.transaction(acme) as conn:
                delivered = (
                    await conn.execute(
                        text(
                            "SELECT u.part_size FROM ingestion.uploads u JOIN ingestion.batches b"
                            " ON b.tenant_id = u.tenant_id AND b.upload_id = u.id WHERE u.size = :size"
                        ),
                        {"size": large.stat().st_size},
                    )
                ).scalar_one_or_none()
                seen = (
                    await conn.execute(
                        text("SELECT last_seen_at, version FROM ingestion.agents WHERE id = :id"), {"id": new.agent.id}
                    )
                ).one()
            if seen.last_seen_at is not None and delivered and not list((data / "queue").iterdir()):
                break
        assert seen.version == "1.0.0"  # the heartbeat of the running agent
        assert delivered == 16 * 1024 * 1024 and not list((data / "queue").iterdir())
    finally:
        process.terminate()
        await process.wait()
