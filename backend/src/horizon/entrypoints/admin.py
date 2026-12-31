"""Platform operator commands. They run as a one-off operator job (locally, `uv run`; deployed, a Kubernetes Job
with the API's database role and the ClickHouse administrator), never inside a running api or worker pod, which
refuse to start with the ClickHouse administrator (`horizon.core.clickhouse.check_runtime`).

    python -m horizon.entrypoints.admin create-tenant --slug acme --name "Acme Foods"
    python -m horizon.entrypoints.admin deactivate-user --user <id>
    python -m horizon.entrypoints.admin remove-member --tenant <id> --user <id>
    python -m horizon.entrypoints.admin set-member-roles --tenant <id> --user <id> --role viewer [--role ...]
    python -m horizon.entrypoints.admin reset-second-factor --user <id>
    python -m horizon.entrypoints.admin members-sync --tenant <id> [--accept-losses]
    python -m horizon.entrypoints.admin members-sync-enroll --tenant <id> [...] [--tenants-file F]
    python -m horizon.entrypoints.admin clickhouse-identities --tenant <id> [--tenant <id> ...] [--tenants-file F]
        [--retire-previous]
    python -m horizon.entrypoints.admin set-plan --tenant <id> --plan essencial [--active-series-limit N]
        [--planner-seats-limit N] [--frozen-plan-years N|plan]
    python -m horizon.entrypoints.admin sample-load --tenant <id>
    python -m horizon.entrypoints.admin set-billing-terms --tenant <id> --first-month YYYY-MM [--payment-days N]
        [--negotiated-plan enterprise --monthly-fee 35000.00 --extra-block-price 250.00] [--extra-seat-price 90.00]
        [--clear-last-month]
    python -m horizon.entrypoints.admin invoice-final --tenant <id> --last-month YYYY-MM
    python -m horizon.entrypoints.admin billing-enroll --tenant <id> [--tenant <id> ...] [--tenants-file F]
    python -m horizon.entrypoints.admin projection-retention-enroll --tenant <id> [...] [--tenants-file F]
    python -m horizon.entrypoints.admin retention-preview --tenant <id>
    python -m horizon.entrypoints.admin retention-hold --tenant <id> (--reference <request id> | --release)
    python -m horizon.entrypoints.admin projection-redrive --tenant <id> --run <id>
    python -m horizon.entrypoints.admin outbox-parked --tenant <id> [--tenant <id> ...] [--tenants-file F]
    python -m horizon.entrypoints.admin outbox-redrive --tenant <id> [--topic forecasting.run_completed]
    python -m horizon.entrypoints.admin tenant-close --tenant <id> --slug acme --reference <request id>
    python -m horizon.entrypoints.admin tenant-reopen --tenant <id> --slug acme
    python -m horizon.entrypoints.admin tenant-erase-preview --tenant <id>
    python -m horizon.entrypoints.admin tenant-erase --tenant <id> --slug acme --reference <request id>
        --closing <closing id>
    python -m horizon.entrypoints.admin tenant-certify --tenant <id> --slug acme --reference <request id>
        --output <new file>
    python -m horizon.entrypoints.admin user-export --user <id> --reference <request id> --output <new file>
    python -m horizon.entrypoints.admin user-correct --user <id> --reference <request id> --changes <JSON file>
    python -m horizon.entrypoints.admin user-delete --user <id> --reference <request id> --email-file <file>
        [--leave-without-admin]
    python -m horizon.entrypoints.admin publish-weights chronos_bolt_small --from <directory>
    python -m horizon.entrypoints.admin audit-seal --tenant <id> [...] [--tenants-file F]
    python -m horizon.entrypoints.admin audit-enroll --tenant <id> [...] [--tenants-file F]
    python -m horizon.entrypoints.admin audit-check --tenant <id> [...] [--tenants-file F] --from YYYY-MM-DD
        [--to YYYY-MM-DD]

Creating a tenant first creates its organization in Keycloak (alias the slug, attribute `tenant_id`) as the
realm's client `horizon-provisioner` (HORIZON_KEYCLOAK_PROVISIONER_SECRET), then the tenant row: the same command
again, with the same slug and name, completes a creation that failed in between, or prints the tenant it made.
The tenant's encryption key is made with the row (08 §6): no tenant exists without one, and the command run again for
a tenant that has none makes it. On AWS this needs HORIZON_TENANT_KEY_POLICY and the key provisioning policy.
It also creates its ClickHouse users where ClickHouse is configured, with the ClickHouse
administrator's credentials (HORIZON_CH_ADMIN_*). `clickhouse-identities` does it again for existing tenants: after
a failed creation, for tenants made before ClickHouse, or for a rotation (`provision_tenant`): a pass with the new
HORIZON_CH_PASSWORD_VERSION, then, once every runtime has it, a pass with `--retire-previous`. Tenants are listed
explicitly, or one id per line in `--tenants-file`: the operator's own tenant inventory, since the tenants table is
readable one tenant at a time (forced RLS).

`audit-seal` seals the tenants' closed audit days that have no digest yet, and `audit-check` compares a period of
their log with the digests (08 §10). Both run as the audit worker: its database role (`audit_rt`) and the audit
bucket's identity. The operator names the tenants, as for `clickhouse-identities`. `audit-check` prints one line
per finding, as `<tenant> <day> <kind> [<event id>]`, and exits with 1 when it finds anything. A tenant that
fails is named on stderr, the others still run, and the command exits with 1. The audit worker does both every day
for an enrolled tenant: creating a tenant enrols it, and `audit-enroll` does it for tenants made before.

`clickhouse-identities` also creates or rotates the two users that are no tenant's: the one that deletes projection rows
and the one that makes the users of new tenants.

Creating a tenant also enrols it in the daily comparison of its members (issue #511); `members-sync-enroll` does it for
one whose creation stopped before that.
Creating a tenant also enrols it in the daily usage job (issue #113); `billing-enroll` does it for tenants made
before it, and `set-plan` puts a tenant on a plan (pricing §3), with limits of its own if given,
and the years its contract keeps frozen plans (`plan`: the plan's own period; not given: as recorded).
`set-billing-terms` records what was agreed with a tenant (issue #572): the first month to invoice, the days to pay and
negotiated prices, in reais. Without terms a tenant is never invoiced. The command replaces what was recorded: a price
left out is the price list's again (pricing §3), and invoices already issued keep theirs.
The last month that `invoice-final` recorded stays, unless `--clear-last-month` for a customer who comes back.
The invoices are made on the
1st of each month, by the job that this makes due. `invoice-final`, before `tenant-close`, makes the ones of a customer
who leaves up to the month named, which is charged whole, and none after it. It starts a workflow and waits for it, so
it needs the API's grant key and Temporal. It exits with 1 when an invoice is held for review.
Creating a tenant also enrols it in the weekly retention passes: of the projections (issue #281), and of old forecast
runs and frozen plans (issue #463); `projection-retention-enroll` does it for tenants made before them. The last two
delete for good: `retention-preview` first lists what they would delete and what holds the rest, one line each, as
`<run|plan> <id> <since> <due|what holds it>`, and deletes nothing. `retention-hold` stops both for a tenant, until
`--release`. It also keeps the tenant's usage records and, for every tenant, the audit log's old months (issue #464).
`sample-load` asks for the sample data of a trial tenant (issue #49, docs/04-operations/customer-onboarding.md): the
scheduler loads it through the ingestion pipeline and ends with a published forecast. It refuses a tenant that has data
of its own or is not active, is audited, and run again it loads nothing twice.
`projection-redrive` starts the projection load
of one completed run once more, as its own workflow on the projection queue, after a failed load; it needs the
API's grant key (HORIZON_KEY_SERVICE, HORIZON_GRANT_KEY) and Temporal, and is audited.

`outbox-parked` prints how many outbox events of each tenant are parked, as `<tenant> <count>`. Once the cause is
fixed, `outbox-redrive` makes one tenant's parked events (or those of one topic) pending again and its dispatcher
due; a consumer that took an event before makes no second effect. It is audited per topic, with the count (#303).

`deactivate-user` disables a user in Keycloak, `remove-member` removes them from one tenant's organization; both
end every session of the user, which revokes their refresh tokens, so their API access ends within 5 minutes, and
record it in the audit log of each tenant concerned (`tenancy.deactivate_user`, `tenancy.remove_member`). The user
is Keycloak's user id, the `sub` of their tokens. `set-member-roles` gives a member of a tenant exactly the roles
named, ends their sessions and records the roles before and after (`tenancy.set_member_roles`); it is the one command
that runs as the client `horizon-members` (HORIZON_KEYCLOAK_MEMBERS_SECRET, ADR-0023). `remove-member` and
`set-member-roles` refuse to take a tenant's last tenant admin (`last_tenant_admin`): make someone else one first.
`deactivate-user` is never refused, and names the tenants it leaves without one.
`members-sync` makes a tenant's list of members (`tenancy.members`, what `GET /v1/members` answers) the identity
provider's, as the identity worker does every day (`tenancy.sync_members`, #511). It refuses to take many members at
once from the list unless the operator, having looked, says `--accept-losses` (docs/04-operations/members-sync.md).
`deactivate-user`, `remove-member`, `set-member-roles` and `members-sync` keep that list, which only the database role
`identity_rt` may write, so they run with it (ADR-0023).
`reset-second-factor` deletes the OTP and WebAuthn credentials of a
local account that lost them, ends its sessions and records it in each of its tenants (`tenancy.reset_second_factor`):
the user enrols again at their next sign-in, so the operator first confirms who is asking (infra/keycloak/README.md).
`tenant-close` ends the access of a tenant that leaves, and starts the 14 days after which its data may be erased;
`tenant-reopen` undoes it (ADR-0026, docs/04-operations/tenant-offboarding.md). Neither deletes anything. They ask for
the tenant's slug besides its id, and run with the database role `offboard_rt`, which no running process holds.
`tenant-erase` erases a closed tenant once the 14 days are over, FOR GOOD, in ClickHouse, the lake, Keycloak and
PostgreSQL (ADR-0028). It wants the id of the closing too, which `tenant-erase-preview` prints with what each store
holds and every reason to refuse. The same command goes on after a stop, and once done looks for what was written since.
`tenant-certify` issues the certificate, at least 7 days later, when no store has anything of the tenant; it locks a
copy in the audit bucket (HORIZON_AUDIT_BUCKET), and the same command writes the customer's text again.
It needs the settings of every store, the ClickHouse administrator's included, and the lake identity `offboard`.
`user-export`, `user-correct` and `user-delete` answer a user who asks for their data, its correction or its deletion
(ADR-0027, docs/04-operations/data-subject-requests.md), in Keycloak and in every tenant, with the database role
`subject_rt`, which no running process holds either. `--realm suppliers` is for a person of a supplier (ADR-0036), whose
account the client `horizon-supplier-accounts` reaches. Personal data goes in and out through files, never through the
command line or the output, which shells, job definitions and logs keep. `user-delete` cannot be undone.
Every command here makes the context of a tenant it acts for with `horizon.core.operator.operator_context` (ADR-0021).

`publish-weights` uploads a pretrained model's weights to `models/` in the lake, once per version the code pins
(`horizon.ml.foundation.PRETRAINED`), from a local copy of the upstream files at the pinned revision. It checks every
file's SHA-256 first and writes only what is missing. It needs lake credentials that may write `models/`, which no
runtime has: locally the administrator's, deployed the operator's.

`create-tenant` and the provisioner (`horizon.entrypoints.provisioner`) are the two ways to create a tenant, by the same
steps. What it takes is held by no process that serves requests (ADR-0021): the admin console only records that somebody
asked, and the provisioner takes no request from the network (ADR-0031).
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import os
import sys
from collections.abc import AsyncIterator, Sequence
from contextlib import asynccontextmanager
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Literal
from uuid import UUID

import httpx
from temporalio.client import WorkflowFailureError
from temporalio.service import RPCError

from horizon.core import model_weights
from horizon.core.clickhouse import (
    ClickHouse,
    ClickHouseError,
    TenantIdentities,
    admin_credentials,
    provision_retention,
    provision_tenant,
    provision_tenant_users_maker,
)
from horizon.core.database import create_database_engine
from horizon.core.db_roles import ADMIN, API, AUDITOR, IDENTITY, OFFBOARD, SUBJECT
from horizon.core.grants import tenant_grants_from_settings
from horizon.core.operator import operator_context
from horizon.core.outbox import TOPIC
from horizon.core.permissions import ROLES
from horizon.core.platform.key_service import KeyServiceError, tenant_key_creator
from horizon.core.platform.object_storage import ObjectStorage, ObjectStorageError
from horizon.core.settings import Settings, SettingsError, load_settings
from horizon.core.temporal import connect
from horizon.core.tenancy import TenantContext
from horizon.core.tenant_status import tenant_is_active
from horizon.core.unit_of_work import UnitOfWork
from horizon.core.workflows.ending import WorkflowsStillOpen
from horizon.core.workflows.outbox_dispatch import parked_count, redrive_parked
from horizon.core.workflows.runs import StartedRuns
from horizon.entrypoints.tenant_enrolment import enrol_retention, enrol_tenant
from horizon.ml.foundation import PRETRAINED
from horizon.modules.audit import api as audit
from horizon.modules.audit.api import Actor
from horizon.modules.billing import api as billing
from horizon.modules.forecasting.application.projections import request_redrive
from horizon.modules.forecasting.application.run_retention import preview_runs
from horizon.modules.forecasting.domain.errors import ForecastingError
from horizon.modules.forecasting.workflows.retention_starter import start_redrive
from horizon.modules.planning import api as planning
from horizon.modules.suppliers import api as suppliers
from horizon.modules.tenancy import api as tenancy
from horizon.modules.trials import api as trials

# Commands that write the tenants' members, as the identity worker's database role (ADR-0023).
_MEMBERS = frozenset({"deactivate-user", "remove-member", "set-member-roles", "members-sync"})
# Commands that end or restore a tenant's access, with a database role of their own (ADR-0026).
_CLOSING = frozenset({"tenant-close", "tenant-reopen"})
# Commands that erase a closed tenant, with the same role (ADR-0028).
_ERASING = frozenset({"tenant-erase-preview", "tenant-erase", "tenant-certify"})
# Commands that answer a data subject, with a database role of their own (ADR-0027).
_SUBJECT = frozenset({"user-export", "user-correct", "user-delete"})
CUSTOMERS, SUPPLIERS = "customers", "suppliers"  # the realms of a data subject's account
_NEW_ADMIN = "make someone one with set-member-roles --role tenant-admin"
_IDENTITY_TIMEOUT = 10.0  # seconds per call to Keycloak's admin API
_INVOICE_WAIT = 600.0  # seconds for a customer's last invoices, which take a few: a worker may be starting


async def _publish_weights(settings: Settings, name: str, source: Path) -> list[str]:
    storage = ObjectStorage.from_settings(settings)
    try:
        return await model_weights.publish(storage, PRETRAINED[name], source)
    finally:
        storage.close()


async def _create_tenant(settings: Settings, slug: str, name: str) -> tenancy.Tenant:
    create_key = tenant_key_creator(settings)  # refuses a missing setting before anything is made
    engine = create_database_engine(settings)
    try:
        unit_of_work = UnitOfWork(engine)
        async with httpx.AsyncClient(timeout=_IDENTITY_TIMEOUT) as http:
            tenant = await tenancy.create_tenant(
                unit_of_work,
                slug=slug,
                name=name,
                actor=Actor.operator("create-tenant"),
                organizations=tenancy.KeycloakOrganizations.from_settings(settings, http),
                create_key=create_key,
            )
        await enrol_tenant(unit_of_work, operator_context(tenant.id))
        return tenant
    finally:
        await engine.dispose()


async def _refuse_erased(settings: Settings, tenant_ids: Sequence[UUID]) -> None:
    engine = create_database_engine(settings)
    try:
        for tenant_id in tenant_ids:
            await tenancy.refuse_erased(UnitOfWork(engine), operator_context(tenant_id))
    finally:
        await engine.dispose()


async def _set_plan(
    settings: Settings,
    tenant_id: UUID,
    plan: str,
    active_series_limit: int | None,
    frozen_plan_years: int | Literal["plan"] | None,
    planner_seats_limit: int | None = None,
) -> None:
    engine = create_database_engine(settings)
    unit_of_work, context = UnitOfWork(engine), operator_context(tenant_id)
    try:
        await tenancy.refuse_erased(unit_of_work, context)
        await billing.set_plan(
            unit_of_work,
            context,
            plan,
            active_series_limit=active_series_limit,
            planner_seats_limit=planner_seats_limit,
            frozen_plan_years=frozen_plan_years,
            actor=Actor.operator("set-plan"),
            now=datetime.now(UTC),
        )
    finally:
        await engine.dispose()


async def _set_terms(settings: Settings, tenant_id: UUID, terms: billing.Terms, clear_last_month: bool) -> datetime:
    engine = create_database_engine(settings)
    unit_of_work, context = UnitOfWork(engine), operator_context(tenant_id)
    try:
        await tenancy.refuse_erased(unit_of_work, context)
        return await billing.set_terms(
            unit_of_work,
            context,
            terms,
            actor=Actor.operator("set-billing-terms"),
            now=datetime.now(UTC),
            clear_last_month=clear_last_month,
        )
    finally:
        await engine.dispose()


async def _final_invoice(settings: Settings, tenant_id: UUID, last_month: date) -> tuple[int, billing.Invoice | None]:
    """Make the invoices up to `last_month`: how many are held, and the last one if it was its turn. Raises
    `SettingsError` without the grant key, `TimeoutError` when no worker ends the job in time."""
    grants = tenant_grants_from_settings(settings)
    if grants is None:
        raise SettingsError("the job needs a tenant grant; set HORIZON_KEY_SERVICE and HORIZON_GRANT_KEY")
    engine = create_database_engine(settings)
    unit_of_work, context = UnitOfWork(engine), operator_context(tenant_id)
    try:
        await tenancy.refuse_erased(unit_of_work, context)
        if not await tenant_is_active(unit_of_work, context):
            raise billing.InvalidTerms("the tenant is closed, or does not exist: the last invoice comes before that")
        now = datetime.now(UTC)
        actor = Actor.operator("invoice-final")
        await billing.end_billing(unit_of_work, context, last_month, actor=actor, now=now)
        runs = StartedRuns.in_postgres(unit_of_work)
        handle = await billing.start_invoices(await connect(settings), grants, runs, context, now)
        _, held = await asyncio.wait_for(handle.result(), _INVOICE_WAIT)
        return held, await billing.invoice_of(unit_of_work, context, last_month)
    finally:
        await engine.dispose()


async def _enroll(settings: Settings, tenant_ids: Sequence[UUID]) -> None:
    engine = create_database_engine(settings)
    try:
        for tenant_id in tenant_ids:
            unit_of_work, context = UnitOfWork(engine), operator_context(tenant_id)
            await tenancy.refuse_erased(unit_of_work, context)
            await billing.enroll(unit_of_work, context, now=datetime.now(UTC))
    finally:
        await engine.dispose()


async def _load_sample(settings: Settings, tenant_id: UUID) -> None:
    engine = create_database_engine(settings)
    try:
        unit_of_work, context = UnitOfWork(engine), operator_context(tenant_id)
        await tenancy.refuse_erased(unit_of_work, context)
        await trials.request_sample(unit_of_work, context, actor=Actor.operator("sample-load"), now=datetime.now(UTC))
    finally:
        await engine.dispose()


async def _enroll_members_sync(settings: Settings, tenant_ids: Sequence[UUID]) -> None:
    engine = create_database_engine(settings)
    try:
        for tenant_id in tenant_ids:
            unit_of_work, context = UnitOfWork(engine), operator_context(tenant_id)
            await tenancy.refuse_erased(unit_of_work, context)
            await tenancy.enroll_members_sync(unit_of_work, context, now=datetime.now(UTC))
    finally:
        await engine.dispose()


async def _enroll_retention(settings: Settings, tenant_ids: Sequence[UUID]) -> None:
    engine = create_database_engine(settings)
    try:
        for tenant_id in tenant_ids:
            await enrol_retention(UnitOfWork(engine), operator_context(tenant_id))
    finally:
        await engine.dispose()


async def _preview_retention(settings: Settings, tenant_id: UUID) -> list[str]:
    """One line for each frozen plan and run past its retention: what it is, since when, and what holds it."""
    engine = create_database_engine(settings)
    try:
        unit_of_work, context = UnitOfWork(engine), operator_context(tenant_id)
        plans = await planning.preview_plans(unit_of_work, context)
        runs = await preview_runs(unit_of_work, context)
    finally:
        await engine.dispose()
    found = [("plan", one.plan_version_id, one.frozen_at, one.held_by) for one in plans]
    found += [("run", one.run_id, one.ended_at, one.held_by) for one in runs]
    return [f"{kind} {item} {since:%Y-%m-%d} {held_by or 'due'}" for kind, item, since, held_by in found]


async def _hold_retention(settings: Settings, tenant_id: UUID, reference: str | None) -> bool:
    """Make the hold, or end it without a `reference`; whether that changed anything."""
    engine = create_database_engine(settings)
    try:
        unit_of_work, context, actor = UnitOfWork(engine), operator_context(tenant_id), Actor.operator("retention-hold")
        if reference is None:
            return await tenancy.release_retention(unit_of_work, context, actor=actor)
        return await tenancy.hold_retention(unit_of_work, context, reference, actor=actor)
    finally:
        await engine.dispose()


async def _enroll_audit(settings: Settings, tenant_ids: Sequence[UUID]) -> None:
    engine = create_database_engine(settings)
    try:
        for tenant_id in tenant_ids:
            unit_of_work, context = UnitOfWork(engine), operator_context(tenant_id)
            await tenancy.refuse_erased(unit_of_work, context)
            await audit.enroll(unit_of_work, context, now=datetime.now(UTC))
    finally:
        await engine.dispose()


async def _redrive(settings: Settings, tenant_id: UUID, run_id: UUID) -> str:
    """Start the re-drive; returns its workflow id. Raises `SettingsError` without the grant key."""
    grants = tenant_grants_from_settings(settings)
    if grants is None:
        raise SettingsError("a re-drive issues a tenant grant; set HORIZON_KEY_SERVICE and HORIZON_GRANT_KEY")
    engine = create_database_engine(settings)
    try:
        context = operator_context(tenant_id)
        unit_of_work = UnitOfWork(engine)
        await tenancy.refuse_erased(unit_of_work, context)
        client = await connect(settings)
        runs = StartedRuns.in_postgres(unit_of_work)
        return await request_redrive(
            unit_of_work,
            context,
            run_id,
            lambda: start_redrive(client, grants, runs, context, run_id, now=datetime.now(UTC)),
            actor=Actor.operator("projection-redrive"),
        )
    finally:
        await engine.dispose()


async def _redrive_outbox(settings: Settings, tenant_id: UUID, topic: str | None) -> dict[str, int]:
    """Re-drive the tenant's parked outbox events, audited per topic in the same transaction."""
    engine = create_database_engine(settings)
    unit_of_work, context = UnitOfWork(engine), operator_context(tenant_id)
    try:
        await tenancy.refuse_erased(unit_of_work, context)
        async with unit_of_work.transaction(context) as connection:
            redriven = await redrive_parked(connection, context, topic)
            for name, count in redriven.items():
                await audit.record(
                    connection,
                    tenant_id,
                    Actor.operator("outbox-redrive"),
                    "outbox.redriven",
                    target=("tenant", tenant_id),
                    details={"topic": name, "count": count},
                )
        return redriven
    finally:
        await engine.dispose()


async def _count_parked(settings: Settings, tenant_ids: Sequence[UUID]) -> list[tuple[UUID, int]]:
    engine = create_database_engine(settings)
    try:
        unit_of_work = UnitOfWork(engine)
        return [(tenant_id, await parked_count(unit_of_work, operator_context(tenant_id))) for tenant_id in tenant_ids]
    finally:
        await engine.dispose()


async def _deactivate_user(settings: Settings, user_id: UUID) -> tenancy.Deactivation:
    engine = create_database_engine(settings)
    try:
        async with httpx.AsyncClient(timeout=_IDENTITY_TIMEOUT) as http:
            return await tenancy.deactivate_user(
                UnitOfWork(engine),
                user_id=user_id,
                actor=Actor.operator("deactivate-user"),
                directory=tenancy.KeycloakOrganizations.from_settings(settings, http),
                contexts=operator_context,
            )
    finally:
        await engine.dispose()


async def _remove_member(settings: Settings, tenant_id: UUID, user_id: UUID) -> bool:
    engine = create_database_engine(settings)
    try:
        async with httpx.AsyncClient(timeout=_IDENTITY_TIMEOUT) as http:
            return await tenancy.remove_member(
                UnitOfWork(engine),
                operator_context(tenant_id),
                user_id=user_id,
                actor=Actor.operator("remove-member"),
                directory=tenancy.KeycloakOrganizations.from_settings(settings, http),
            )
    finally:
        await engine.dispose()


async def _set_member_roles(settings: Settings, tenant_id: UUID, user_id: UUID, roles: frozenset[str]) -> bool:
    engine = create_database_engine(settings)
    try:
        async with httpx.AsyncClient(timeout=_IDENTITY_TIMEOUT) as http:
            return await tenancy.set_member_roles(
                UnitOfWork(engine),
                operator_context(tenant_id),
                user_id=user_id,
                roles=roles,
                actor=Actor.operator("set-member-roles"),
                # The provisioner may not map roles (08 §2)
                directory=tenancy.KeycloakOrganizations.for_members(settings, http),
            )
    finally:
        await engine.dispose()


async def _sync_members(settings: Settings, tenant_id: UUID, *, accept_losses: bool) -> tenancy.Synced:
    engine = create_database_engine(settings)
    try:
        async with httpx.AsyncClient(timeout=_IDENTITY_TIMEOUT) as http:
            return await tenancy.sync_members(
                UnitOfWork(engine),
                operator_context(tenant_id),
                actor=Actor.operator("members-sync"),
                directory=tenancy.KeycloakOrganizations.from_settings(settings, http),
                in_parts=True,
                accept_losses=accept_losses,
            )
    finally:
        await engine.dispose()


async def _reset_second_factor(settings: Settings, user_id: UUID) -> tenancy.SecondFactorReset:
    engine = create_database_engine(settings)
    try:
        async with httpx.AsyncClient(timeout=_IDENTITY_TIMEOUT) as http:
            return await tenancy.reset_second_factor(
                UnitOfWork(engine),
                user_id=user_id,
                actor=Actor.operator("reset-second-factor"),
                directory=tenancy.KeycloakOrganizations.from_settings(settings, http),
                contexts=operator_context,
            )
    finally:
        await engine.dispose()


async def _close_tenant(settings: Settings, tenant_id: UUID, slug: str, reference: str) -> tenancy.Closed:
    engine = create_database_engine(settings)
    try:
        async with httpx.AsyncClient(timeout=_IDENTITY_TIMEOUT) as http:
            return await tenancy.close_tenant(
                UnitOfWork(engine),
                operator_context(tenant_id),
                slug=slug,
                reference=reference,
                actor=Actor.operator("tenant-close"),
                directory=tenancy.KeycloakOrganizations.from_settings(settings, http),
            )
    finally:
        await engine.dispose()


async def _reopen_tenant(settings: Settings, tenant_id: UUID, slug: str) -> bool:
    engine = create_database_engine(settings)
    try:
        async with httpx.AsyncClient(timeout=_IDENTITY_TIMEOUT) as http:
            return await tenancy.reopen_tenant(
                UnitOfWork(engine),
                operator_context(tenant_id),
                slug=slug,
                actor=Actor.operator("tenant-reopen"),
                directory=tenancy.KeycloakOrganizations.from_settings(settings, http),
            )
    finally:
        await engine.dispose()


@asynccontextmanager
async def _erasure(
    settings: Settings, tenant_id: UUID
) -> AsyncIterator[tuple[UnitOfWork, TenantContext, list[tenancy.ErasedStore], tenancy.TemporalWorkflows]]:
    """The stores that an erasure reaches, in the order it empties them. Raises `SettingsError` when one is not set: an
    erasure never skips a store."""
    clickhouse, identities = ClickHouse.from_settings(settings), TenantIdentities.from_settings(settings)
    administrator = admin_credentials(settings)
    if clickhouse is None or identities is None or administrator is None:
        raise SettingsError("set HORIZON_CH_URL, HORIZON_CH_KEY, HORIZON_CH_ADMIN_USER and HORIZON_CH_ADMIN_PASSWORD")
    if settings.s3_bucket is None:
        raise SettingsError("set HORIZON_S3_BUCKET")
    engine, storage, context = (
        create_database_engine(settings),
        ObjectStorage.from_settings(settings),
        operator_context(tenant_id),
    )
    try:
        async with httpx.AsyncClient(timeout=_IDENTITY_TIMEOUT) as http:
            directory = tenancy.KeycloakOrganizations.from_settings(settings, http)
            supplier_accounts = (
                None
                if settings.keycloak_supplier_accounts_secret is None
                else tenancy.KeycloakOrganizations.for_suppliers(settings, http)
            )
            unit_of_work = UnitOfWork(engine)

            async def known_users() -> list[UUID]:
                return await tenancy.known_users(unit_of_work, context)

            stores: list[tenancy.ErasedStore] = [
                tenancy.ClickHouseStore(clickhouse, administrator, identities, context),
                tenancy.LakeStore(storage, context),
                tenancy.IdentityStore(directory, tenant_id, known_users),
                suppliers.SupplierAccountStore(unit_of_work, context, supplier_accounts),
            ]
            workflows = tenancy.TemporalWorkflows(await connect(settings), context)
            yield unit_of_work, context, stores, workflows
    finally:
        storage.close()
        await clickhouse.aclose()
        await engine.dispose()


async def _preview_erasure(settings: Settings, tenant_id: UUID) -> tenancy.ErasurePreview:
    async with _erasure(settings, tenant_id) as (unit_of_work, context, stores, workflows):
        return await tenancy.preview_erasure(
            unit_of_work, context, stores=stores, workflows=workflows, allowed=[audit.AUDIT_KIND]
        )


async def _erase_tenant(
    settings: Settings, tenant_id: UUID, slug: str, reference: str, closing_id: UUID
) -> tenancy.Erased:
    async with _erasure(settings, tenant_id) as (unit_of_work, context, stores, workflows):
        return await tenancy.erase_tenant(
            unit_of_work,
            context,
            slug=slug,
            reference=reference,
            closing_id=closing_id,
            actor=Actor.operator("tenant-erase"),
            stores=stores,
            workflows=workflows,
            allowed=[audit.AUDIT_KIND],
        )


async def _certify_tenant(settings: Settings, tenant_id: UUID, slug: str, reference: str) -> tenancy.Certificate:
    if settings.audit_bucket is None:
        raise SettingsError("set HORIZON_AUDIT_BUCKET")
    bucket = ObjectStorage.from_settings(settings.model_copy(update={"s3_bucket": settings.audit_bucket}))
    locked_for = timedelta(days=settings.audit_lock_days) if settings.audit_lock_days else tenancy.LOCKED_FOR
    try:
        async with _erasure(settings, tenant_id) as (unit_of_work, context, stores, workflows):
            return await tenancy.certify_tenant(
                unit_of_work,
                context,
                slug=slug,
                reference=reference,
                actor=Actor.operator("tenant-certify"),
                stores=stores,
                workflows=workflows,
                certificates=tenancy.Certificates(bucket, locked_for=locked_for),
            )
    finally:
        bucket.close()


def _subjects(settings: Settings, http: httpx.AsyncClient, realm: str) -> tenancy.SubjectDirectory:
    """Where the accounts of the realm are: the customers' users, or suppliers' people (ADR-0036)."""
    customers = tenancy.KeycloakOrganizations.from_settings(settings, http)
    if realm == CUSTOMERS:
        return customers
    return tenancy.SupplierSubjects(tenancy.KeycloakOrganizations.for_suppliers(settings, http), customers)


async def _export_user(settings: Settings, user_id: UUID, reference: str, realm: str) -> tenancy.Export:
    engine = create_database_engine(settings)
    try:
        async with httpx.AsyncClient(timeout=_IDENTITY_TIMEOUT) as http:
            return await tenancy.export_user(
                UnitOfWork(engine),
                user_id=user_id,
                reference=reference,
                actor=Actor.operator("user-export"),
                directory=_subjects(settings, http, realm),
                contexts=operator_context,
                of_suppliers=realm != CUSTOMERS,
            )
    finally:
        await engine.dispose()


async def _correct_user(
    settings: Settings, user_id: UUID, reference: str, correction: tenancy.Correction, realm: str
) -> list[UUID]:
    engine = create_database_engine(settings)
    try:
        async with httpx.AsyncClient(timeout=_IDENTITY_TIMEOUT) as http:
            return await tenancy.correct_user(
                UnitOfWork(engine),
                user_id=user_id,
                correction=correction,
                reference=reference,
                actor=Actor.operator("user-correct"),
                directory=_subjects(settings, http, realm),
                contexts=operator_context,
                of_suppliers=realm != CUSTOMERS,
            )
    finally:
        await engine.dispose()


async def _delete_user(
    settings: Settings, user_id: UUID, reference: str, email: str, *, leave_without_admin: bool, realm: str
) -> tenancy.Deletion:
    engine = create_database_engine(settings)
    try:
        async with httpx.AsyncClient(timeout=_IDENTITY_TIMEOUT) as http:
            return await tenancy.delete_user(
                UnitOfWork(engine),
                user_id=user_id,
                email=email,
                reference=reference,
                leave_without_admin=leave_without_admin,
                actor=Actor.operator("user-delete"),
                directory=_subjects(settings, http, realm),
                contexts=operator_context,
                of_suppliers=realm != CUSTOMERS,
            )
    finally:
        await engine.dispose()


async def _provision(settings: Settings, tenant_ids: Sequence[UUID], *, keep_previous: bool = True) -> None:
    """The tenants' ClickHouse users. Raises `SettingsError` when ClickHouse or its administrator is not set."""
    clickhouse = ClickHouse.from_settings(settings)
    identities = TenantIdentities.from_settings(settings)
    admin = admin_credentials(settings)
    if clickhouse is None or identities is None or admin is None:
        raise SettingsError("set HORIZON_CH_URL, HORIZON_CH_KEY, HORIZON_CH_ADMIN_USER and HORIZON_CH_ADMIN_PASSWORD")
    try:
        await provision_retention(clickhouse, admin, identities, keep_previous=keep_previous)
        await provision_tenant_users_maker(clickhouse, admin, identities, keep_previous=keep_previous)
        for tenant_id in tenant_ids:
            await provision_tenant(clickhouse, admin, identities, tenant_id, keep_previous=keep_previous)
    finally:
        await clickhouse.aclose()


async def _audit(settings: Settings, tenant_ids: Sequence[UUID], period: tuple[date, date] | None) -> bool:
    """Seal (`period` None) or check the tenants' audit days. True when every tenant ran and nothing was found."""
    engine = create_database_engine(settings)
    storage = ObjectStorage.from_settings(settings)
    digests = audit.DigestStore(storage, lock_days=settings.audit_lock_days, versioned=settings.object_retention)
    clean = True
    try:
        for tenant_id in tenant_ids:
            context, now = operator_context(tenant_id), datetime.now(UTC)
            try:
                if period is None:
                    result = await audit.seal_pending(UnitOfWork(engine), digests, context, now=now)
                    print(f"{tenant_id} sealed {len(result.sealed)} day(s), through {result.through or '-'}")
                    continue
                checked = await audit.check_period(UnitOfWork(engine), digests, context, *period, now=now)
            except Exception as error:  # noqa: BLE001 - one tenant's failure must not stop the others
                print(f"{tenant_id} failed: {type(error).__name__}", file=sys.stderr)
                clean = False
                continue
            for month in checked.dropped:
                print(f"{tenant_id} {month:%Y-%m} not checked: dropped, more than 5 years old", file=sys.stderr)
            for month in checked.unproved:
                print(f"{tenant_id} {month:%Y-%m} not all checked: digests of it have expired", file=sys.stderr)
            for finding in checked.findings:
                clean = False
                event = "" if finding.event_id is None else f" {finding.event_id}"
                print(f"{finding.tenant_id} {finding.day.isoformat()} {finding.kind.value}{event}")
    finally:
        await engine.dispose()
        storage.close()
    return clean


def _admin_settings() -> Settings:
    """The administrator's settings: locally, only the `admin` role gets the ClickHouse administrator and the lake's
    root user."""
    return load_settings(local_database_role=ADMIN)


def _read_ids(path: Path | None) -> list[UUID]:
    if path is None:
        return []
    return [UUID(line.strip()) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


def _billing_command(arguments: argparse.Namespace) -> int:
    """`set-plan`, and the daily jobs that a command makes due as the API's role."""
    try:
        tenant_ids = (
            [arguments.tenant]
            if arguments.command == "set-plan"
            else [*arguments.tenant, *_read_ids(arguments.tenants_file)]
        )
        settings = load_settings()
    except ValueError:
        print(f"{arguments.command}: a line of the tenants file is not a tenant id", file=sys.stderr)
        return 2
    except SettingsError as error:
        print(f"configuration: {error}", file=sys.stderr)
        return 2
    if not tenant_ids:
        print(f"{arguments.command}: name tenants with --tenant or --tenants-file", file=sys.stderr)
        return 2
    if not settings.database_configured:
        print("configuration: the database is not configured (HORIZON_PG_*)", file=sys.stderr)
        return 2
    try:
        if arguments.command == "set-plan":
            asyncio.run(
                _set_plan(
                    settings,
                    arguments.tenant,
                    arguments.plan,
                    arguments.active_series_limit,
                    arguments.frozen_plan_years,
                    arguments.planner_seats_limit,
                )
            )
            print(f"tenant {arguments.tenant} is on {arguments.plan}")
        elif arguments.command == "members-sync-enroll":
            asyncio.run(_enroll_members_sync(settings, tenant_ids))
            print(f"daily comparison of members due for {len(tenant_ids)} tenant(s)")
        else:
            asyncio.run(_enroll(settings, tenant_ids))
            print(f"daily usage due for {len(tenant_ids)} tenant(s)")
    except billing.BillingError as error:
        print(f"{error.code}: {error}", file=sys.stderr)
        return 1
    return 0


def _invoice_command(arguments: argparse.Namespace) -> int:
    """`set-billing-terms` and `invoice-final`."""
    tenant_id = arguments.tenant
    try:
        settings = load_settings()
        if not settings.database_configured:
            raise SettingsError("the database is not configured (HORIZON_PG_*)")
        if arguments.command == "set-billing-terms":
            terms = billing.Terms(
                first_month=arguments.first_month,
                payment_days=arguments.payment_days,
                negotiated_plan=arguments.negotiated_plan,
                monthly_fee=arguments.monthly_fee,
                extra_block=arguments.extra_block_price,
                extra_seat=arguments.extra_seat_price,
            )
            due = asyncio.run(_set_terms(settings, tenant_id, terms, arguments.clear_last_month))
            print(f"tenant {tenant_id} is invoiced from {terms.first_month:%Y-%m}; next job {due:%Y-%m-%d %H:%M} UTC")
            return 0
        held, last = asyncio.run(_final_invoice(settings, tenant_id, arguments.last_month))
    except SettingsError as error:
        print(f"configuration: {error}", file=sys.stderr)
        return 2
    except billing.BillingError as error:
        print(f"{error.code}: {error}", file=sys.stderr)
        return 1
    except TimeoutError:
        print("invoice-final: no worker ended the job in time; run this again", file=sys.stderr)
        return 1
    except (RPCError, WorkflowFailureError) as error:
        print(f"invoice-final: the job failed ({type(error).__name__}); run this again", file=sys.stderr)
        return 1
    if last is None:
        print("invoice-final: earlier months came first; run this again", file=sys.stderr)
        return 1
    if last.total is not None:
        print(f"{last.month:%Y-%m}: R$ {billing.reais(last.total)}, due on {last.due_on}")
    if held:
        print(
            f"{held} invoice(s) held for review; {last.month:%Y-%m}: {last.review_reason or 'issued'}", file=sys.stderr
        )
    return 1 if held else 0


def _projection_command(arguments: argparse.Namespace) -> int:
    try:
        tenant_ids = (
            [arguments.tenant]
            if arguments.command == "projection-redrive"
            else [*arguments.tenant, *_read_ids(arguments.tenants_file)]
        )
        settings = load_settings()
    except ValueError:
        print(f"{arguments.command}: a line of the tenants file is not a tenant id", file=sys.stderr)
        return 2
    except SettingsError as error:
        print(f"configuration: {error}", file=sys.stderr)
        return 2
    if not tenant_ids:
        print(f"{arguments.command}: name tenants with --tenant or --tenants-file", file=sys.stderr)
        return 2
    if not settings.database_configured:
        print("configuration: the database is not configured (HORIZON_PG_*)", file=sys.stderr)
        return 2
    if arguments.command == "projection-retention-enroll":
        asyncio.run(_enroll_retention(settings, tenant_ids))
        print(f"retention of projections, runs and frozen plans due for {len(tenant_ids)} tenant(s)")
        return 0
    try:
        workflow_id = asyncio.run(_redrive(settings, arguments.tenant, arguments.run))
    except SettingsError as error:
        print(f"configuration: {error}", file=sys.stderr)
        return 2
    except ForecastingError as error:
        print(f"{error.code}: {error}", file=sys.stderr)
        return 1
    print(f"re-drive started: {workflow_id}")
    return 0


def _years(value: str) -> int | Literal["plan"]:
    return "plan" if value == "plan" else int(value)


def _month(value: str) -> date:
    return datetime.strptime(value, "%Y-%m").replace(tzinfo=UTC).date()


def _reais(value: str) -> int:
    try:
        return billing.centavos(value)
    except ValueError as error:
        raise argparse.ArgumentTypeError(str(error)) from None


def _topic(value: str) -> str:
    if not TOPIC.fullmatch(value):
        raise argparse.ArgumentTypeError("a topic is named like 'forecasting.run_completed'")
    return value


def _outbox_command(arguments: argparse.Namespace) -> int:
    redrive = arguments.command == "outbox-redrive"
    try:
        tenant_ids = [arguments.tenant] if redrive else [*arguments.tenant, *_read_ids(arguments.tenants_file)]
    except ValueError:
        print(f"{arguments.command}: a line of the tenants file is not a tenant id", file=sys.stderr)
        return 2
    if not tenant_ids:
        print(f"{arguments.command}: name tenants with --tenant or --tenants-file", file=sys.stderr)
        return 2
    try:
        settings = load_settings()
    except SettingsError as error:
        print(f"configuration: {error}", file=sys.stderr)
        return 2
    if not settings.database_configured:
        print("configuration: the database is not configured (HORIZON_PG_*)", file=sys.stderr)
        return 2
    if redrive:
        redriven = asyncio.run(_redrive_outbox(settings, arguments.tenant, arguments.topic))
        for topic, count in redriven.items():
            print(f"{topic}: {count} event(s) pending again")
        if not redriven:
            print("no parked events to re-drive")
        return 0
    for tenant_id, count in asyncio.run(_count_parked(settings, tenant_ids)):
        print(f"{tenant_id} {count}")
    return 0


def _subject_command(arguments: argparse.Namespace, settings: Settings) -> int:
    """Personal data is read from files and written to one, and never printed."""
    if arguments.command == "user-export":
        try:  # before the export is made and recorded; readable by its owner only
            output = os.open(arguments.output, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        except OSError as error:
            print(f"user-export: the output must be a new file ({type(error).__name__})", file=sys.stderr)
            return 2
        written = False
        try:
            with os.fdopen(output, "wb") as file:
                made = asyncio.run(_export_user(settings, arguments.user, arguments.reference, arguments.realm))
                content = json.dumps(made.document, default=str, ensure_ascii=False, indent=2).encode()
                file.write(content)
            written = True
        finally:
            if not written:
                arguments.output.unlink(missing_ok=True)
        print(f"exported; audited in {len(made.tenants)} tenant(s); SHA-256 {hashlib.sha256(content).hexdigest()}")
        return 0
    try:
        given = (arguments.changes if arguments.command == "user-correct" else arguments.email_file).read_text("utf-8")
        values = json.loads(given) if arguments.command == "user-correct" else {}
    except (OSError, ValueError) as error:  # never the text itself: it is personal data
        print(f"{arguments.command}: the file cannot be read ({type(error).__name__})", file=sys.stderr)
        return 2
    if arguments.command == "user-correct":
        correction = tenancy.correction_of(values if isinstance(values, dict) else {})
        if arguments.realm == SUPPLIERS and correction.fields != ["email"]:
            print("user-correct: a supplier's person has an address and no name", file=sys.stderr)
            return 2
        tenants = asyncio.run(_correct_user(settings, arguments.user, arguments.reference, correction, arguments.realm))
        print(f"corrected: {', '.join(correction.fields)}; audited in {len(tenants)} tenant(s)")
        return 0
    print("the user is locked out first; the deletion goes on about 6 minutes later", file=sys.stderr)
    deleted = asyncio.run(
        _delete_user(
            settings,
            arguments.user,
            arguments.reference,
            given,
            leave_without_admin=arguments.leave_without_admin,
            realm=arguments.realm,
        )
    )
    print(
        f"account deleted, {deleted.deleted} row(s) deleted and {deleted.cleared} cleared; "
        f"audited in {len(deleted.tenants)} tenant(s). What is kept, and why:"
    )
    for what, how_long, why in tenancy.kept_after_deletion():
        print(f"- {what}. {how_long}. {why}")
    for tenant_id in deleted.without_admin:
        print(f"warning: tenant {tenant_id} has no tenant admin now: {_NEW_ADMIN}", file=sys.stderr)
    return 0


def _erasure_command(arguments: argparse.Namespace, settings: Settings) -> int:
    if arguments.command == "tenant-certify":
        issued = asyncio.run(_certify_tenant(settings, arguments.tenant, arguments.slug, arguments.reference))
        try:  # it is issued by now, and the same command gives it again
            with arguments.output.open("x", encoding="utf-8") as file:
                file.write(issued.for_the_customer)
        except OSError as error:
            print(
                f"tenant-certify: issued, but the output must be a new file ({type(error).__name__})", file=sys.stderr
            )
            return 1
        print(f"certified; audited. SHA-256 of the locked certificate: {issued.sha256}")
        print("tomorrow: audit-seal and audit-check for this tenant, then schedule the deletion of its key")
        return 0
    if arguments.command == "tenant-erase":
        erased = asyncio.run(
            _erase_tenant(settings, arguments.tenant, arguments.slug, arguments.reference, arguments.closing)
        )
        for store, count in erased.now.items():
            print(f"{store}: {count} erased")
        if not erased.now:
            print("nothing of the tenant was left")
        print(f"nothing is left since {erased.erasure.erased_at:%Y-%m-%d %H:%M} UTC. Run this again tomorrow, to look,")
        print("and tenant-certify once 7 days went by and the lake removed its old versions (about 9 days)")
        return 0
    found = asyncio.run(_preview_erasure(settings, arguments.tenant))
    print(f"tenant {found.tenant.id} ({found.tenant.slug}, {found.tenant.name}): {found.tenant.status}")
    if found.closing is not None:
        closing = found.closing
        print(f"closing {closing.id}, reference {closing.reference}, closed {closing.closed_at:%Y-%m-%d %H:%M} UTC")
    for store, held in found.held.items():
        print(f"{store}: {json.dumps({name: count for name, count in held.items() if count})}")
    if found.erasure is not None:
        print(f"its erasure began {found.erasure.begun_at:%Y-%m-%d %H:%M} UTC: tenant-erase goes on with it")
        return 0
    for reason in found.refusals:
        print(f"refused: {reason}")
    print("it may not be erased now" if found.refusals else "tenant-erase would erase all of this FOR GOOD")
    return 1 if found.refusals else 0


def _database_role(command: str) -> str:
    if command in _MEMBERS:
        return IDENTITY
    if command in _SUBJECT:
        return SUBJECT
    return OFFBOARD if command in _CLOSING | _ERASING else API


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m horizon.entrypoints.admin", description=__doc__.splitlines()[0])
    commands = parser.add_subparsers(dest="command", required=True)
    create = commands.add_parser("create-tenant", help="create an active tenant")
    create.add_argument("--slug", required=True, help="3 to 40 of a-z, 0-9 and -, starting with a letter")
    create.add_argument("--name", required=True, help="the company name, 1 to 200 characters")
    identities = commands.add_parser("clickhouse-identities", help="create or update tenants' ClickHouse users")
    identities.add_argument("--tenant", type=UUID, action="append", default=[], help="a tenant id; repeatable")
    identities.add_argument("--tenants-file", type=Path, help="a file of tenant ids, one per line")
    identities.add_argument(
        "--retire-previous", action="store_true", help="accept only the current password version (a rotation's end)"
    )
    plan = commands.add_parser("set-plan", help="put a tenant on a plan")
    plan.add_argument("--tenant", type=UUID, required=True, help="the tenant id")
    plan.add_argument("--plan", required=True, choices=sorted(billing.PLANS), help="the plan (pricing §3)")
    plan.add_argument("--active-series-limit", type=int, help="a negotiated limit in place of the plan's")
    plan.add_argument(
        "--planner-seats-limit",
        type=int,
        help="how many planner seats, extra ones included, in place of the plan's; left out, it is the plan's again",
    )
    plan.add_argument(
        "--frozen-plan-years",
        type=_years,
        help="how long the contract keeps frozen plans, or `plan` for the plan's own period; left out, nothing changes",
    )
    terms = commands.add_parser(
        "set-billing-terms", help="record what was agreed with a tenant, which starts invoicing"
    )
    terms.add_argument("--first-month", type=_month, required=True, help="the first month to invoice, YYYY-MM")
    terms.add_argument(
        "--payment-days", type=int, default=billing.PAYMENT_DAYS, help="from the invoice to its due date (default: 15)"
    )
    terms.add_argument(
        "--negotiated-plan", choices=sorted(billing.PLANS), help="the plan that the fee and the block price are of"
    )
    terms.add_argument("--monthly-fee", type=_reais, help="in reais, like 35000.00, in place of the price list's")
    terms.add_argument("--extra-block-price", type=_reais, help="in reais, of 1,000 active series above the limit")
    terms.add_argument(
        "--extra-seat-price", type=_reais, help="in reais a month, of a planner seat sold beyond the plan's"
    )
    terms.add_argument(
        "--clear-last-month", action="store_true", help="invoice again a customer whose last month was recorded"
    )
    final = commands.add_parser("invoice-final", help="make the last invoice of a customer who leaves")
    final.add_argument("--last-month", type=_month, required=True, help="the last month to invoice, YYYY-MM")
    for command in (terms, final):
        command.add_argument("--tenant", type=UUID, required=True, help="the tenant id")
    enroll = commands.add_parser("billing-enroll", help="make tenants' daily usage job due")
    enroll.add_argument("--tenant", type=UUID, action="append", default=[], help="a tenant id; repeatable")
    enroll.add_argument("--tenants-file", type=Path, help="a file of tenant ids, one per line")
    load = commands.add_parser("sample-load", help="load the sample data into an empty tenant, up to a first forecast")
    load.add_argument("--tenant", type=UUID, required=True, help="the tenant id")
    sync_due = commands.add_parser("members-sync-enroll", help="make tenants' daily comparison of members due")
    sync_due.add_argument("--tenant", type=UUID, action="append", default=[], help="a tenant id; repeatable")
    sync_due.add_argument("--tenants-file", type=Path, help="a file of tenant ids, one per line")
    retention = commands.add_parser("projection-retention-enroll", help="make tenants' weekly retention passes due")
    retention.add_argument("--tenant", type=UUID, action="append", default=[], help="a tenant id; repeatable")
    retention.add_argument("--tenants-file", type=Path, help="a file of tenant ids, one per line")
    preview = commands.add_parser(
        "retention-preview", help="list the runs and frozen plans past their retention, and what holds them"
    )
    preview.add_argument("--tenant", type=UUID, required=True, help="the tenant id")
    hold = commands.add_parser(
        "retention-hold",
        help="delete none of a tenant's old runs, frozen plans and usage, and no month of the audit log",
    )
    hold.add_argument("--tenant", type=UUID, required=True, help="the tenant id")
    either = hold.add_mutually_exclusive_group(required=True)
    either.add_argument("--reference", help="the id of the request to hold them, no names")
    either.add_argument("--release", action="store_true", help="end the hold")
    redrive = commands.add_parser("projection-redrive", help="load one completed run's projections once more")
    redrive.add_argument("--tenant", type=UUID, required=True, help="the tenant id")
    redrive.add_argument("--run", type=UUID, required=True, help="the forecast run id")
    parked = commands.add_parser("outbox-parked", help="print how many outbox events of each tenant are parked")
    parked.add_argument("--tenant", type=UUID, action="append", default=[], help="a tenant id; repeatable")
    parked.add_argument("--tenants-file", type=Path, help="a file of tenant ids, one per line")
    again = commands.add_parser("outbox-redrive", help="make a tenant's parked outbox events pending again")
    again.add_argument("--tenant", type=UUID, required=True, help="the tenant id")
    again.add_argument("--topic", type=_topic, help="only the events of this topic")
    deactivate = commands.add_parser("deactivate-user", help="disable a user and end their sessions")
    deactivate.add_argument("--user", type=UUID, required=True, help="the user's Keycloak id (`sub`)")
    remove = commands.add_parser("remove-member", help="remove a user from a tenant and end their sessions")
    remove.add_argument("--tenant", type=UUID, required=True, help="the tenant id")
    remove.add_argument("--user", type=UUID, required=True, help="the user's Keycloak id (`sub`)")
    roles = commands.add_parser("set-member-roles", help="give a member exactly these roles and end their sessions")
    roles.add_argument("--tenant", type=UUID, required=True, help="the tenant id")
    roles.add_argument("--user", type=UUID, required=True, help="the user's Keycloak id (`sub`)")
    roles.add_argument(
        "--role", action="append", required=True, choices=sorted(ROLES), help="a role the member will hold; repeatable"
    )
    weights = commands.add_parser("publish-weights", help="upload a pretrained model's pinned weights to the lake")
    weights.add_argument("model", choices=sorted(PRETRAINED), help="the model's name in the zoo")
    weights.add_argument("--from", dest="source", type=Path, required=True, help="a local copy of its files")
    reset = commands.add_parser(
        "reset-second-factor", help="delete a local account's OTP and WebAuthn credentials and end its sessions"
    )
    reset.add_argument("--user", type=UUID, required=True, help="the user's Keycloak id (`sub`)")
    sync = commands.add_parser("members-sync", help="make a tenant's list of members the identity provider's")
    sync.add_argument("--tenant", type=UUID, required=True, help="the tenant id")
    sync.add_argument(
        "--accept-losses", action="store_true", help="correct the list even if many members go; look at them first"
    )
    close = commands.add_parser("tenant-close", help="end a tenant's access and start its waiting period")
    close.add_argument("--reference", required=True, help="the id of the customer's written request, no names")
    reopen = commands.add_parser("tenant-reopen", help="undo a tenant's closing")
    preview_erasure = commands.add_parser(
        "tenant-erase-preview", help="print what a closed tenant holds and why it may not be erased yet"
    )
    preview_erasure.add_argument("--tenant", type=UUID, required=True, help="the tenant id")
    erase_tenant = commands.add_parser(
        "tenant-erase",
        help="erase a closed tenant in every store, for good; run again to go on, or to look once more",
    )
    erase_tenant.add_argument("--reference", required=True, help="the reference it was closed with")
    erase_tenant.add_argument("--closing", type=UUID, required=True, help="the closing's id, from the preview")
    certify = commands.add_parser(
        "tenant-certify", help="look in every store again, 7 days after the erasure, and issue its certificate"
    )
    certify.add_argument("--reference", required=True, help="the reference it was closed with")
    certify.add_argument("--output", type=Path, required=True, help="a new file: the certificate for the customer")
    for command in (close, reopen, erase_tenant, certify):
        command.add_argument("--tenant", type=UUID, required=True, help="the tenant id")
        command.add_argument("--slug", required=True, help="the tenant's slug, typed: it must match the id")
    export = commands.add_parser("user-export", help="write what is held about a user to a new file")
    export.add_argument("--output", type=Path, required=True, help="a file that does not exist yet")
    correct = commands.add_parser("user-correct", help="correct a user's e-mail or name")
    correct.add_argument(
        "--changes", type=Path, required=True, help="a JSON file with email, first_name or last_name, the new values"
    )
    erase = commands.add_parser("user-delete", help="delete a user's data and account; it cannot be undone")
    erase.add_argument("--email-file", type=Path, required=True, help="a file with the user's e-mail: it must match")
    erase.add_argument("--leave-without-admin", action="store_true", help="go on for the last tenant admin of a tenant")
    for command in (export, correct, erase):
        command.add_argument("--user", type=UUID, required=True, help="the user's Keycloak id (`sub`)")
        command.add_argument("--reference", required=True, help="the id of the request in the register, no names")
        command.add_argument(
            "--realm",
            choices=(CUSTOMERS, SUPPLIERS),
            default=CUSTOMERS,
            help="where the account is: a customer's user, or a person of a supplier (default: %(default)s)",
        )
    seal = commands.add_parser("audit-seal", help="seal the tenants' closed audit days into locked digests")
    check = commands.add_parser("audit-check", help="compare a period of the tenants' audit log with its digests")
    due = commands.add_parser("audit-enroll", help="make tenants' daily audit seal and check due")
    for command in (seal, check, due):
        command.add_argument("--tenant", type=UUID, action="append", default=[], help="a tenant id; repeatable")
        command.add_argument("--tenants-file", type=Path, help="a file of tenant ids, one per line")
    check.add_argument("--from", dest="start", type=date.fromisoformat, required=True, help="first day, UTC")
    check.add_argument("--to", dest="end", type=date.fromisoformat, help="last day, UTC (default: the last sealed)")
    arguments = parser.parse_args(argv)

    try:
        if arguments.command in ("set-plan", "billing-enroll", "members-sync-enroll"):
            return _billing_command(arguments)
        if arguments.command in ("set-billing-terms", "invoice-final"):
            return _invoice_command(arguments)
        if arguments.command in ("projection-retention-enroll", "projection-redrive"):
            return _projection_command(arguments)
        if arguments.command in ("outbox-parked", "outbox-redrive"):
            return _outbox_command(arguments)
    except tenancy.TenantErased as error:
        print(f"{error.code}: {error}", file=sys.stderr)
        return 1

    if arguments.command == "publish-weights":
        try:
            written = asyncio.run(_publish_weights(_admin_settings(), arguments.model, arguments.source))
        except model_weights.WeightsChanged as error:
            print(f"publish-weights: {error}", file=sys.stderr)
            return 1
        except (SettingsError, ObjectStorageError) as error:
            print(f"lake: {error}", file=sys.stderr)
            return 1
        print(f"{arguments.model}: {len(written)} file(s) uploaded, the others were there")
        return 0

    if arguments.command in {"audit-seal", "audit-check", "audit-enroll"}:
        try:
            tenant_ids = [*arguments.tenant, *_read_ids(arguments.tenants_file)]
        except ValueError:
            print(f"{arguments.command}: a line of the tenants file is not a tenant id", file=sys.stderr)
            return 2
        if not tenant_ids:
            print(f"{arguments.command}: name tenants with --tenant or --tenants-file", file=sys.stderr)
            return 2
        try:
            enrolling = arguments.command == "audit-enroll"  # writes due work, which only the API's role may
            settings = load_settings() if enrolling else load_settings(local_database_role=AUDITOR)
        except SettingsError as error:
            print(f"configuration: {error}", file=sys.stderr)
            return 2
        if enrolling:
            try:
                asyncio.run(_enroll_audit(settings, tenant_ids))
            except tenancy.TenantErased as error:
                print(f"{error.code}: {error}", file=sys.stderr)
                return 1
            print(f"daily audit due for {len(tenant_ids)} tenant(s)")
            return 0
        period = None if arguments.command == "audit-seal" else (arguments.start, arguments.end or date.max)
        return 0 if asyncio.run(_audit(settings, tenant_ids, period)) else 1

    if arguments.command == "clickhouse-identities":
        try:
            tenant_ids = [*arguments.tenant, *_read_ids(arguments.tenants_file)]
        except ValueError:
            print("clickhouse-identities: a line of the tenants file is not a tenant id", file=sys.stderr)
            return 2
        if not tenant_ids:
            print("clickhouse-identities: name tenants with --tenant or --tenants-file", file=sys.stderr)
            return 2
        try:
            settings = _admin_settings()
            if not settings.database_configured:
                raise SettingsError("set HORIZON_PG_*: the database says whether a tenant was erased")
            asyncio.run(_refuse_erased(settings, tenant_ids))  # an erased one's users are not made again
            asyncio.run(_provision(settings, tenant_ids, keep_previous=not arguments.retire_previous))
        except tenancy.TenantErased as error:
            print(f"{error.code}: {error}", file=sys.stderr)
            return 1
        except (SettingsError, ClickHouseError) as error:
            print(f"clickhouse: {error}", file=sys.stderr)
            return 1
        print(f"ClickHouse users ready for {len(tenant_ids)} tenant(s)")
        return 0

    try:
        settings = load_settings(local_database_role=_database_role(arguments.command))
    except SettingsError as error:
        print(f"configuration: {error}", file=sys.stderr)
        return 2
    if not settings.database_configured:
        print("configuration: the database is not configured (HORIZON_PG_*)", file=sys.stderr)
        return 2
    try:
        if arguments.command in _ERASING:
            return _erasure_command(arguments, settings)
        if arguments.command in _SUBJECT:
            return _subject_command(arguments, settings)
        if arguments.command == "deactivate-user":
            ended = asyncio.run(_deactivate_user(settings, arguments.user))
            print(f"user deactivated, sessions ended; audited in {len(ended.tenants)} tenant(s)")
            for tenant_id in ended.without_admin:
                print(f"warning: tenant {tenant_id} has no tenant admin now: {_NEW_ADMIN}", file=sys.stderr)
            for tenant_id in ended.unchecked:
                print(f"warning: tenant {tenant_id} may have no tenant admin now: {_NEW_ADMIN}", file=sys.stderr)
            return 0
        if arguments.command == "remove-member":
            removed = asyncio.run(_remove_member(settings, arguments.tenant, arguments.user))
            print(f"{'member removed' if removed else 'not a member'}, sessions ended; audited")
            return 0
        if arguments.command == "set-member-roles":
            changed = asyncio.run(
                _set_member_roles(settings, arguments.tenant, arguments.user, frozenset(arguments.role))
            )
            print(f"{'roles changed' if changed else 'already held exactly these roles'}, sessions ended; audited")
            return 0
        if arguments.command == "members-sync":
            synced = asyncio.run(_sync_members(settings, arguments.tenant, accept_losses=arguments.accept_losses))
            if synced.closed:
                print("the tenant is closed: nothing was compared")
                return 0
            print(f"{synced.members} member(s) compared, {synced.corrections} corrected; audited")
            if synced.lost_its_admins:
                print(f"warning: the tenant has no tenant admin now: {_NEW_ADMIN}", file=sys.stderr)
            return 0
        if arguments.command == "tenant-close":
            closed = asyncio.run(_close_tenant(settings, arguments.tenant, arguments.slug, arguments.reference))
            print(
                f"tenant closed, sessions of {closed.members} member(s) ended; nothing was deleted. "
                f"Its data may be erased from {closed.closing.erase_after:%Y-%m-%d %H:%M} UTC; "
                "until then tenant-reopen undoes this"
            )
            return 0
        if arguments.command == "tenant-reopen":
            reopened = asyncio.run(_reopen_tenant(settings, arguments.tenant, arguments.slug))
            print("tenant reopened; audited" if reopened else "the tenant was reopened before; its users can sign in")
            return 0
        if arguments.command == "sample-load":
            asyncio.run(_load_sample(settings, arguments.tenant))
            print("sample data asked for; the scheduler loads it and publishes a forecast; audited")
            return 0
        if arguments.command == "retention-preview":
            for line in asyncio.run(_preview_retention(settings, arguments.tenant)):
                print(line)
            return 0
        if arguments.command == "retention-hold":
            changed = asyncio.run(_hold_retention(settings, arguments.tenant, arguments.reference))
            state = "released" if arguments.release else "held"
            print(f"retention {state}; audited" if changed else f"retention was {state} before; nothing changed")
            if not arguments.release:
                print("it also keeps every month of the audit log, for all tenants. If one may turn 5 years old in it,")
                print("turn off the audit bucket's lifecycle rule: docs/04-operations/data-retention.md, section 6")
            return 0
        if arguments.command == "reset-second-factor":
            done = asyncio.run(_reset_second_factor(settings, arguments.user))
            print(
                f"{done.credentials} second-factor credential(s) deleted, sessions ended; "
                f"audited in {len(done.tenants)} tenant(s); the user enrols again at the next sign-in"
            )
            return 0
        tenant = asyncio.run(_create_tenant(settings, arguments.slug, arguments.name))
    except SettingsError as error:
        print(f"configuration: {error}", file=sys.stderr)
        return 2
    except (tenancy.TenancyError, trials.TrialsError) as error:
        print(f"{error.code}: {error}", file=sys.stderr)
        return 1
    except tenancy.IdentityProviderRefused as error:  # the provisioning client's secret or roles, a proxy
        print(f"identity provider: {error}", file=sys.stderr)
        return 1
    except KeyServiceError as error:
        print(f"key service: {error}. Once that is solved, run the same command again", file=sys.stderr)
        return 1
    except (ClickHouseError, ObjectStorageError, WorkflowsStillOpen, RPCError) as error:  # tenant-erase
        print(f"{type(error).__name__}: {error}. Once that is solved, run the same command again", file=sys.stderr)
        return 1
    print(f"tenant created: {tenant.id} ({tenant.slug})")
    clickhouse = _admin_settings()
    if clickhouse.ch_url is None:
        return 0
    try:
        asyncio.run(_provision(clickhouse, [tenant.id]))
    except (SettingsError, ClickHouseError) as error:
        print(f"clickhouse: {error}; run clickhouse-identities --tenant {tenant.id}", file=sys.stderr)
        return 1
    print("ClickHouse users created")
    return 0


if __name__ == "__main__":
    sys.exit(main())
