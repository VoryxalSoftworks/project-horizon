"""The operator's side of retention (issue #463) on a migrated throwaway database: the preview, the hold and what makes
the passes due. Run `make up` first."""

from __future__ import annotations

import asyncio
import io
from datetime import UTC, datetime

import pytest
from alembic import command
from alembic.config import Config
from local_database import BACKEND
from retention_support import YEAR, Past, with_past
from sqlalchemy.exc import DBAPIError

from horizon.core.db_roles import API
from horizon.core.settings import load_settings
from horizon.core.tenancy import TenantContext
from horizon.entrypoints import admin
from horizon.modules.forecasting.infrastructure import expired_runs_table
from horizon.modules.tenancy import api as tenancy

pytestmark = [pytest.mark.integration, pytest.mark.usefixtures("local_lake")]


def test_the_preview_is_what_the_pass_deletes(migrated: str, tenants: list[TenantContext]) -> None:
    async def scenario(x: Past) -> None:
        await x.subscribe("essencial")
        due, shown, base = await x.run(500), await x.run(500), await x.run(1500)
        await x.publish(shown)
        frozen = await x.plan(base, 3 * YEAR)
        before = (await x.runs(), await x.plans())

        lines = await admin._preview_retention(load_settings(local_database_role=API), x.acme.tenant_id)

        said = {(kind, item): held_by for kind, item, _, held_by in (line.split() for line in lines)}
        assert said == {
            ("plan", str(frozen)): "due",
            ("run", str(due)): "due",
            ("run", str(shown)): "published",
            ("run", str(base)): "due_plans",
        }
        assert (await x.runs(), await x.plans()) == before
        assert await x.expire_runs() == (1, 0) and await x.runs() == {shown, base}
        assert await x.expire_plans() == (1, 0, 1) and await x.plans() == set()
        assert await x.expire_runs() == (1, 0) and await x.runs() == {shown}

    with_past(tenants, migrated, scenario)


def test_a_hold_is_made_once_audited_and_released(migrated: str, tenants: list[TenantContext]) -> None:
    async def scenario(x: Past) -> None:
        settings, tenant = load_settings(local_database_role=API), x.acme.tenant_id
        old = await x.run(500)
        with pytest.raises(tenancy.InvalidReference):
            await admin._hold_retention(settings, tenant, "a person's name")
        assert [await admin._hold_retention(settings, tenant, each) for each in ("REQ-1", "REQ-2")] == [True, False]
        assert await x.expire_runs() == (0, 0)
        assert [await admin._hold_retention(settings, tenant, None) for _ in range(2)] == [True, False]
        assert await x.expire_runs() == (1, 0) and old not in await x.runs()
        found = await x.admin.fetch(
            "SELECT action, details ->> 'reference' AS r FROM audit.events WHERE action LIKE 'tenant.retention%' "
            "ORDER BY occurred_at"
        )
        assert [tuple(row) for row in found] == [
            ("tenant.retention_held", "REQ-1"),
            ("tenant.retention_released", "REQ-1"),
        ]

    with_past(tenants, migrated, scenario)


def test_a_hold_waits_for_a_pass_that_runs(migrated: str, tenants: list[TenantContext]) -> None:
    async def scenario(x: Past) -> None:
        settings, tenant = load_settings(local_database_role=API), x.acme.tenant_id
        await x.run(500)
        async with x.work.transaction(x.acme) as connection:
            assert await expired_runs_table.expire_runs(connection, 500, datetime.now(UTC)) == (1, 0)
            holding = asyncio.create_task(admin._hold_retention(settings, tenant, "REQ-1"))
            await asyncio.sleep(1)
            assert not holding.done()  # "held" would be said of a run that is about to go
        assert await holding

    with_past(tenants, migrated, scenario)


def test_a_downgrade_does_not_forget_a_hold(migrated: str, tenants: list[TenantContext]) -> None:
    async def scenario(x: Past) -> None:
        await x.hold()

    with_past(tenants, migrated, scenario)
    config = Config(toml_file=str(BACKEND / "pyproject.toml"), stdout=io.StringIO())
    config.attributes["configure_logging"] = False
    with pytest.raises(DBAPIError, match="tenancy.retention_holds has records"):
        command.downgrade(config, "a4f8d2c6b173")


def test_enrolling_makes_the_three_passes_due_in_order(migrated: str, tenants: list[TenantContext]) -> None:
    async def scenario(x: Past) -> None:
        for _ in range(2):
            await admin._enroll_retention(load_settings(local_database_role=API), [x.acme.tenant_id])
        found = await x.admin.fetch(
            "SELECT kind, due_at FROM core.due_work WHERE kind LIKE '%retention' ORDER BY due_at"
        )
        assert [row["kind"] for row in found] == ["projection-retention", "plan-retention", "run-retention"]
        assert {row["due_at"].weekday() for row in found} == {6}

    with_past(tenants, migrated, scenario)
