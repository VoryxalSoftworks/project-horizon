"""The cross-tenant suite, access half (issue #19, 08-multi-tenancy-and-security §4.4): two tenants with overlapping
codes, and globex trying acme's ids on every way in.

- Routes: every route of the API and of the ingestion gateway, read from the apps.
- Jobs: every activity of every task queue, read from the worker's registry, behind the worker's own interceptor:
  with grants that are not its own, and with a valid grant of globex and acme's ids in the input.
- Cache: every key the routes leave in Valkey, and every resource the code declares.
- Lake: every reader of a run's tables, every object acme has, and the export's file.

A target nobody described fails the suite: a new path parameter, request body or input field needs a line in
`World.ids`, `BODIES`, `QUERIES` or `World.inputs`. Each attack has its control: acme's own request finds what
globex's does not, so a wrong path or a wrong input never passes as isolation. `test_cross_tenant_storage.py` is the
other half: the databases' own policies.

Plans are not in the code yet. What a tenant publishes today is a forecast run, so that is the publication tried here;
planning routes and activities join the sweeps when they are added.

Run `make up` first, then `pytest -m integration`."""

from __future__ import annotations

import asyncio
import hashlib
import inspect
import json
import random
import re
import sys
import typing
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator, Mapping, Sequence
from contextlib import AsyncExitStack, asynccontextmanager
from dataclasses import MISSING, dataclass, field, fields, replace
from datetime import UTC, date, datetime, timedelta
from typing import Any

import asyncpg
import httpx
import live_support
import pytest
from agent_certs import TestCA, forwarded
from fastapi import FastAPI
from fastapi.routing import APIRoute, iter_route_contexts
from live_support import tab
from members_support import InMemoryDirectory
from redis.asyncio import Redis
from supplier_support import InMemoryAccounts
from temporalio.api.common.v1 import Payload
from temporalio.exceptions import ApplicationError
from temporalio.testing import ActivityEnvironment
from temporalio.worker import ActivityInboundInterceptor, ExecuteActivityInput
from test_backtest_runs import WEEKS, history, week
from test_clickhouse_projections import Serving, serving
from test_cross_tenant_storage import serving_tables
from test_data_quality import SMALL
from test_demand_snapshots import committed
from test_forecast_runs import manifest
from test_ingestion import grants, http_put, new_tenant, runtime
from test_ingestion_gateway import enrolled
from test_inventory_snapshots import body as balances
from test_inventory_snapshots import committed as committed_inventory
from test_upload_routes import CSV, HeaderIdentity, mapping_body

from horizon.core import live as hubs
from horizon.core.cache import CachedResource
from horizon.core.clickhouse import provision_tenant
from horizon.core.clickhouse_support import ensure_support_users
from horizon.core.database import create_database_engine
from horizon.core.db_roles import ADMIN, CONSOLE, INGEST, WORKER, local_password
from horizon.core.grants import TenantGrant, TenantGrants
from horizon.core.http.conventions import calls
from horizon.core.http.live import EVENTS
from horizon.core.http.permissions import declared_permission, is_open
from horizon.core.http.scim import PREFIX as SCIM_PREFIX
from horizon.core.lake import InvalidLakePath, TenantLake
from horizon.core.outbox import write_event
from horizon.core.permissions import ROLES, Permission
from horizon.core.platform.object_storage import ObjectStorage
from horizon.core.settings import load_settings
from horizon.core.temporal import tenant_keys
from horizon.core.tenancy import TenantContext
from horizon.core.unit_of_work import UnitOfWork
from horizon.core.workflows.conventions import TenantScoped, workflow_id
from horizon.core.workflows.interceptor import REJECTED, RUN_CHAIN, TenantGrantInterceptor
from horizon.core.workflows.runs import GrantRuns
from horizon.entrypoints import api as api_entrypoint
from horizon.entrypoints import worker
from horizon.modules.audit.api import Actor
from horizon.modules.forecasting import api as forecasting
from horizon.modules.forecasting.workflows.run_input import manifest_json
from horizon.modules.identity.domain.keys import GRANTABLE, PROVISIONING
from horizon.modules.ingestion import api as ingestion
from horizon.modules.notifications.infrastructure.mailer import Mail, MailServerDown
from horizon.modules.tenancy import api as tenancy
from horizon.modules.tenancy.domain import flags
from horizon.modules.tenancy.domain.scim_filter import CORE, GROUP
from horizon.modules.webhooks.infrastructure.sender import Unanswered
from horizon_gateway import app as gateway_entrypoint

pytestmark = pytest.mark.integration

ONLY_ACME = "ACME-ONLY-ITEM"  # a code globex does not have; the others are the same in both tenants
FLAG = tenancy.Flag("planning.scenarios", "planning", date(2099, 1, 1), "a test flag", tenant_choice=True)
PUBLISHED_EVENT = "0197f2f4-0000-7000-8000-000000000133"
KIND = "cross-tenant"  # the kind of the workflows the activities run in here
TENANT_KEY = re.compile(r"t:\{[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}\}:")
FAR = datetime(2099, 1, 1, tzinfo=UTC)
DAY = "2026-12-01"  # the day the jobs record; a route that shows the current month is asked for this one

# What each route with a request body is asked, by method and path. `{name}` is one of acme's ids (`World.ids`): a
# body that names one is an attack like a path that does.
EVENT = {"kind": "promotion", "name": "Launch", "starts_on": "2026-08-03", "ends_on": "2026-08-09"}
UPLOAD = {"filename": "sales.csv", "content_type": CSV, "size": 10}
ITEM = {"description": "Anvil", "uom": "UN"}
LOCATION = {"name": "Plant 1", "location_type": "plant"}
SOON = (datetime.now(UTC) + timedelta(days=9)).isoformat()  # a deadline
FIRST_STAGE, STAGES = "demand", ("demand", "supply", "pre_sop", "executive", "publish")
STAGE = {"owners": ["user-8"], "due_at": SOON}
CYCLE = {"scope": "default", "month": "2031-01", "stages": dict.fromkeys(STAGES, STAGE)}
SHARED = {"name": "Share", "scope": "suppliers", "items": [{"item_code": "A"}], "periods": 2}
EDIT = {"operation": "scale", "value": 2, "scope": []}
INVITATION = {"email": "ana@example.test", "roles": ["viewer"]}
# Open to a key, but no key can succeed there: an invitation is a user's.
FOR_USERS = "POST /v1/invitations:accept"
# Refuse every key, whatever it holds: a key has no profile, is told nothing, and has no part in what people write.
REFUSE_KEYS = {
    "PUT /v1/me/locale",
    "GET /v1/me/notification-preferences",
    "PUT /v1/me/notification-preferences",
    "GET /v1/notifications",
    "GET /v1/notifications/unread-count",
    "POST /v1/notifications/{notification_id}:read",
    "POST /v1/notifications:read-all",
    "POST /v1/plan-versions/{plan_version_id}/comments:query",
    "GET /v1/plan-versions/{plan_version_id}/comments/{comment_id}",
    "GET /v1/plan-versions/{plan_version_id}/comments/{comment_id}/replies",
    "DELETE /v1/plan-versions/{plan_version_id}/comments/{comment_id}",
    "POST /v1/plan-versions/{plan_version_id}/grid:comments",
    "GET /v1/plan-versions/{plan_version_id}/demand-review",
    "GET /v1/sop-cycles",
    "GET /v1/sop-cycles/{cycle_id}",
}
STOCK_ITEMS = {
    "source": "erp",
    "dataset": "items",
    "relation": {"schema": "dbo", "name": "SB1010"},
    "columns": {
        "item_code": {"kind": "column", "value": "B1_COD"},
        "description": {"kind": "column", "value": "B1_DESC"},
        "uom": {"kind": "constant", "value": "UN"},
        "lifecycle_status": {"kind": "constant", "value": "active"},
    },
    "schedule": {"daily_at": "01:00"},
}
BODIES: dict[str, dict[str, Any]] = {
    "POST /v1/api-keys": {"name": "erp", "permissions": sorted(GRANTABLE)},
    "POST /v1/agents": {"name": "plant 1"},
    "POST /v1/agents/{agent_id}:revoke": {},
    "POST /v1/source-mappings": {"name": "items", "agent_id": "{reading_agent_id}", "mapping": STOCK_ITEMS},
    "POST /v1/source-mappings/{source_mapping_id}/versions": {**STOCK_ITEMS, "schedule": {"daily_at": "02:00"}},
    "POST /v1/source-mappings/{source_mapping_id}/versions/{version}:approve": {},
    "POST /v1/source-mappings/{source_mapping_id}:pause": {},
    "POST /v1/events": EVENT,
    "POST /v1/forecast-runs": {
        "snapshot_id": "{snapshot_id}",
        "inventory_snapshot_id": "{inventory_snapshot_id}",
        "as_of": week(WEEKS).isoformat(),
        "horizon": 4,
        "window": WEEKS,
        "backtest": {"horizon": 4, "step": 4, "decision_lag": [2, 3], "origins": 3},
    },
    "POST /v1/forecast-runs/{run_id}/exports": {"kind": "holdout", "format": "csv"},
    "POST /v1/forecast-runs/{run_id}:cancel": {},
    "POST /v1/hierarchies/{hierarchy}/versions": {
        "base_version": 0,
        "levels": [{"level": 1, "name": "SKU"}, {"level": 2, "name": "Brand"}],
        "nodes": [{"node_code": "ACME", "name": "Acme", "level": 2}],
        "leaves": [],
    },
    "POST /v1/metrics:query": {"version": 1, "metrics": ["forecast_quantity"], "run_id": "{run_id}"},
    "POST /v1/plan-versions": {"run_id": "{run_id}", "name": "Plan"},
    "POST /v1/plan-versions/{plan_version_id}:copy": {"run_id": "{run_id}", "name": "Copy"},
    "POST /v1/plan-versions/{plan_version_id}/grid:query": {"rows": [{"hierarchy": "product", "level": 1}]},
    "POST /v1/plan-versions/{plan_version_id}/grid:ranges": {"rows": [{"hierarchy": "product", "level": 1}]},
    "POST /v1/plan-versions/{plan_version_id}/grid:locks": {"rows": [{"hierarchy": "product", "level": 1}]},
    "POST /v1/plan-versions/{plan_version_id}/grid:comments": {
        "rows": [{"hierarchy": "product", "level": 1}],
        "codes": ["A"],
    },
    "POST /v1/plan-versions/{plan_version_id}/exports": {"format": "csv"},
    "POST /v1/plan-versions/{plan_version_id}/comments": {"text": "A test", "adjustment_id": "{adjustment_id}"},
    "POST /v1/plan-versions/{plan_version_id}/comments:query": {"adjustment_id": "{adjustment_id}"},
    "PUT /v1/plan-versions/{plan_version_id}/demand-review": {"owners": ["user-8"], "due_at": SOON},
    "POST /v1/plan-versions/{plan_version_id}/demand-review:sign-off": {"seq": 0},
    "POST /v1/plan-versions/{plan_version_id}/locks": {"scope": [], "base_seq": 0, "reason": "A test"},
    "POST /v1/plan-versions/{plan_version_id}/locks:query": {"scope": []},
    "POST /v1/plan-versions/{plan_version_id}/locks/{lock_id}:unlock": {"reason": "A test"},
    "POST /v1/plan-versions/{plan_version_id}/adjustments": {**EDIT, "base_seq": 1, "reason": "A test"},
    "POST /v1/plan-versions/{plan_version_id}/adjustments:preview": EDIT,
    "POST /v1/plan-versions/{plan_version_id}/adjustments/{adjustment_id}:undo": {"reason": "A test"},
    **{f"POST /v1/plan-versions/{{plan_version_id}}:{move}": {} for move in ("freeze", "publish", "reopen", "submit")},
    "POST /v1/sop-cycles": CYCLE,
    "PUT /v1/sop-cycles/{cycle_id}/plan": {"plan_version_id": "{cycle_plan_version_id}"},
    "PUT /v1/sop-cycles/{cycle_id}/stages/{stage}": STAGE,
    "POST /v1/sop-cycles/{cycle_id}/stages/{stage}:reopen": {"reason": "A test"},
    "POST /v1/sop-cycles/{cycle_id}:cancel": {},
    "POST /v1/sop-cycles/{cycle_id}/tasks": {"stage": FIRST_STAGE, "title": "A test", "assignee": "user-8"},
    "PATCH /v1/sop-cycles/{cycle_id}/tasks/{task_id}": {"title": "Another"},
    "POST /v1/sop-cycles/{cycle_id}/tasks/{task_id}:reopen": {},
    "POST /v1/sop-cycles/{cycle_id}/tasks/{task_id}:cancel": {},
    "POST /v1/items": {"item_code": "A", **ITEM},
    "POST /v1/locations": {"location_code": "L1", **LOCATION},
    "POST /v1/customers": {"customer_code": "C1", "name": "Customer"},
    "POST /v1/channels": {"channel_code": "CH1", "name": "Channel"},
    "PUT /v1/items/{item_id}": ITEM,
    "PUT /v1/locations/{location_id}": LOCATION,
    "PUT /v1/customers/{customer_id}": {"name": "Customer"},
    "PUT /v1/channels/{channel_id}": {"name": "Channel"},
    "POST /v1/invitations": INVITATION,
    "POST /v1/invitations:accept": {},
    "PUT /v1/members/{member_id}/roles": {"roles": ["approver"]},
    "POST /v1/uploads": UPLOAD,
    "POST /v1/uploads/{upload_id}:ingest": {"dataset": "demand_history", "mapping_id": "{mapping_id}"},
    "PUT /v1/me/locale": {"locale": "en"},
    "PUT /v1/me/notification-preferences": {"preferences": [{"kind": "run_failed", "in_app": True, "mail": True}]},
    "POST /v1/notifications/{notification_id}:read": {},
    "POST /v1/notifications:read-all": {},
    "POST /v1/webhooks": {"url": "https://hooks.example.com/in", "events": ["plan_version.published"]},
    "POST /v1/webhooks/{webhook_id}:rotate-secret": {},
    "POST /v1/webhooks/{webhook_id}:enable": {},
    "POST /v1/sso/domains": {"name": "example.com"},
    "POST /v1/support-accesses/{access_id}:approve": {},
    "POST /v1/support-accesses/{access_id}:decline": {},
    "POST /v1/support-accesses/{access_id}:end": {},
    "POST /v1/sso/domains/{domain_id}:verify": {},
    "PUT /v1/sso/connection": {
        "provider": {
            "provider": "entra",
            "directory_id": "00000000-0000-4000-8000-000000000001",
            "client_id": "synthetic",
            "client_secret": "synthetic",
        },
        "groups": [{"group": "planners", "role": "viewer"}],
        "enabled": False,
    },
    f"POST {SCIM_PREFIX}/Users": {"userName": "ana@example.test"},
    f"PUT {SCIM_PREFIX}/Users/{{user_id}}": {"userName": "before@example.test", "displayName": "Changed"},
    f"POST {SCIM_PREFIX}/Groups": {"displayName": "Planners"},
    f"PUT {SCIM_PREFIX}/Groups/{{group_id}}": {"displayName": "Changed", "members": []},
    f"PATCH {SCIM_PREFIX}/Groups/{{group_id}}": {
        "schemas": ["urn:ietf:params:scim:api:messages:2.0:PatchOp"],
        "Operations": [{"op": "remove", "path": "members"}],
    },
    f"PATCH {SCIM_PREFIX}/Users/{{user_id}}": {
        "schemas": ["urn:ietf:params:scim:api:messages:2.0:PatchOp"],
        "Operations": [{"op": "replace", "path": "active", "value": False}],
    },
    "PUT /v1/dq-settings": {"referential_integrity": "warning"},
    "POST /v1/suppliers": {"code": "S-1", "name": "Supplier"},
    "PUT /v1/suppliers/{supplier_id}": {"code": "S-2", "name": "Changed"},
    "POST /v1/suppliers/{supplier_id}:end": {},
    "POST /v1/suppliers/{supplier_id}/people": {"email": "ana@supplier.example"},
    "POST /v1/suppliers/{supplier_id}/people/{person_id}:renew": {},
    "POST /v1/suppliers/{supplier_id}/people/{person_id}:end": {},
    "POST /v1/supplier-shares": {"supplier_id": "{supplier_id}", **SHARED},
    "PUT /v1/supplier-shares/{share_id}": {**SHARED, "name": "Changed"},
    "POST /v1/supplier-shares/{share_id}:end": {},
    "POST /v1/supplier-copies": {"share_ids": ["{ask_share_id}"]},
    "POST /v1/supplier-copies:send": {"copy_ids": ["{send_copy_id}"]},
    "POST /v1/supplier-copies/{copy_id}:withdraw": {},
    "PUT /v1/feature-flags/{key}": {"enabled": False},
    "POST /v1/policy-simulations": {"run_id": "{run_id}", "policies": [{"name": "faster", "lead_time_days": 1}]},
    "POST /v1/replenishment-calculations": {"plan_version_id": "{published_plan_version_id}"},
    "PUT /v1/recommendations/{recommendation_id}/quantity": {"revision": 1, "quantity": 7},
    "POST /v1/recommendations:accept": {"recommendations": [{"id": "{accept_recommendation_id}", "revision": 1}]},
    "POST /v1/recommendations:reject": {
        "recommendations": [{"id": "{reject_recommendation_id}", "revision": 1}],
        "reason": "other",
    },
    "POST /v1/recommendations:reopen": {"recommendations": [{"id": "{reopen_recommendation_id}", "revision": 1}]},
    "POST /v1/purchase-releases": {"recommendations": [{"id": "{release_recommendation_id}", "revision": 1}]},
    "POST /v1/purchase-releases/{release_id}/exports": {"format": "csv"},
    "POST /v1/transfer-releases": {"recommendations": [{"id": "{release_transfer_recommendation_id}", "revision": 1}]},
    "POST /v1/transfer-releases/{release_id}/exports": {"format": "csv"},
    "PUT /v1/inventory/supply-network": {"base_version": 1, "locations": [{"location_code": "L1"}]},
    "PUT /v1/inventory/policy-defaults": {"lead_time_days": 9},
    "PUT /v1/inventory/policies": {"policies": [{"item_code": "A", "lead_time_days": 9}]},
    "PUT /v1/inventory/replenishment-settings": {"automatic": True},
    "PUT /v1/inventory/segmentation-settings": {
        **{"a_share": 0.7, "b_share": 0.9, "x_limit": 0.4, "y_limit": 0.8},
        "service_levels": {
            "AX": 0.99,
            "AY": 0.98,
            "AZ": 0.96,
            "BX": 0.95,
            "BY": 0.94,
            "BZ": 0.9,
            "CX": 0.9,
            "CY": 0.88,
            "CZ": 0.8,
        },
    },
    "PUT /v1/forecast-schedules/{scope}": {"every": "daily", "time": "07:00", "time_zone": "America/Sao_Paulo"},
    "PUT /v1/uploads/{upload_id}/mappings/{dataset}": mapping_body(SMALL),
    "POST /agent/v1/heartbeat": {},
    "POST /agent/v1/uploads": UPLOAD,
    "POST /agent/v1/uploads/{upload_id}/parts/{number}": {},
    "POST /agent/v1/uploads/{upload_id}:abort": {},
    "POST /agent/v1/uploads/{upload_id}:ingest": {"dataset": "demand_history", "mapping_id": "{mapping_id}"},
}
# Query parameters that name a row, by route. Both callers are the user `user-1`, each in its own tenant.
QUERIES: dict[str, dict[str, str]] = {
    "GET /v1/audit-events": {"actor_id": "user-1", "target_id": "{upload_id}"},
    "GET /v1/supplier-shares": {"supplier_id": "{supplier_id}"},
    "GET /v1/supplier-copies": {"share_id": "{share_id}"},
    "GET /v1/webhook-deliveries": {"webhook_id": "{webhook_id}"},
    "GET /v1/plan-versions/{plan_version_id}/people": {"q": "ze"},
    "GET /v1/usage": {"month": DAY[:7]},
}
# Ids that the request above cannot name besides, and the test that sends another tenant's.
TRIED_APART = {
    # A request names a run or a plan, never both.
    "POST /v1/metrics:query": {"plan_version_id": "test_plan_metrics.py::test_another_tenants_plan_is_not_found"},
}
# Routes no tenant is signed in to, or that act on the caller's certificate alone, and what covers them.
NOT_ATTACKED = {
    "GET /healthz": "the process is up",
    "GET /readyz": "the names and states of the dependencies",
    "GET /version": "the build",
    "GET /openapi.json": "the contract",
    "GET /v1/datasets": "the canonical datasets, the same for every tenant",
    "GET /v1/agent-plan-key": "the fingerprint of the environment's plan key, the same for every tenant",
    **dict.fromkeys(
        (
            f"GET {SCIM_PREFIX}/{path}"
            for path in (
                *("ServiceProviderConfig", "ResourceTypes", "ResourceTypes/User", "ResourceTypes/Group"),
                *("Schemas", f"Schemas/{CORE}", f"Schemas/{GROUP}"),
            )
        ),
        "what SCIM there is, the same for every tenant",
    ),
    "GET /agent/v1/plan": "test_source_mappings.py: it takes no id, and an agent gets its own plan",
    "POST /agent/v1/enrol": "test_agent_enrolment.py: another tenant's code is refused like a wrong one",
    "POST /agent/v1/certificate": "test_agent_enrolment.py: it takes a signing request and no id",
}
# Activities whose input names a row they do not use.
NO_ROW = {"forecasting.projections": "says whether this worker projects runs"}


def uncovered(what: str, how: str) -> str:
    return f"the cross-tenant suite does not cover the {what} yet: {how} (test_cross_tenant_access.py)"


class NoMail:
    """No attack may reach the mail server."""

    def send(self, mail: Mail) -> None:
        raise MailServerDown("unreachable")


class NoWebhook:
    """Nor a customer's server."""

    async def send(self, url: str, headers: Mapping[str, str], body: bytes) -> int:
        raise Unanswered("connection_failed")


@dataclass(frozen=True)
class Job:
    """An activity of the worker, with what its queue's worker puts around it."""

    name: str
    fn: Callable[..., Any]
    takes: type[TenantScoped]
    runs: GrantRuns


@dataclass(frozen=True)
class Surface:
    """An app and how each tenant calls it."""

    name: str
    app: FastAPI
    http: httpx.AsyncClient
    headers: Mapping[TenantContext, Mapping[str, str]]
    by_key: bool = False  # the callers are API keys
    holds: frozenset[Permission] = GRANTABLE  # what those keys hold

    def routes(self) -> list[str]:
        """`METHOD /path` of every route, hidden ones included. For keys, those a key may be given."""
        return sorted(
            route
            for route, callable_by_key in self._routes().items()
            # No role reaches SCIM: `scim_surface` attacks it.
            if callable_by_key or not (self.by_key or f" {SCIM_PREFIX}/" in route)
        )

    def closed(self) -> list[str]:
        """The `/v1` routes that need a permission no key can hold, or refuse every key."""
        routes = self._routes().items()
        return sorted(r for r, by_key in routes if not by_key and " /v1/" in r and f" {SCIM_PREFIX}/" not in r)

    def _routes(self) -> dict[str, bool]:
        """Every route, and whether a key with every permission it can hold may call it."""
        found = {}
        for context in iter_route_contexts(self.app.routes):
            api_route = isinstance(context.original_route, APIRoute)  # not the framework's own, such as the contract
            needs = list(calls(context.dependant)) if api_route else []
            by_key = any(declared_permission(call) in self.holds for call in needs)
            by_key = by_key or (self.holds == GRANTABLE and any(is_open(call) for call in needs))
            for method in context.methods or ():  # what has none is in `sockets`
                if method not in ("HEAD", "OPTIONS"):
                    route = f"{method} {context.path}"
                    found[route] = by_key and route not in REFUSE_KEYS
        return found

    def sockets(self) -> list[str]:
        """The paths of what is no route with a method: sockets, and anything mounted."""
        return sorted(str(one.path) for one in iter_route_contexts(self.app.routes) if not one.methods)

    def references(self, route: str) -> set[str]:
        """The ids a request may name outside its path, optional ones included: body fields and query parameters."""
        method, path = route.split(" ", 1)
        contract = self.app.openapi()
        operation = contract["paths"].get(path, {}).get(method.lower(), {})
        body = operation.get("requestBody", {}).get("content", {}).get("application/json", {}).get("schema", {})
        schema = contract["components"]["schemas"].get(body.get("$ref", "").rsplit("/", 1)[-1], body)
        names = [
            *schema.get("properties", {}),
            *(p["name"] for p in operation.get("parameters", []) if p["in"] == "query"),
        ]
        return {name for name in names if name.endswith(("_id", "_ids"))}


@dataclass
class World:
    """acme with one of everything, globex with its own master data, and the clients the attacks use."""

    acme: TenantContext
    globex: TenantContext
    admin: asyncpg.Connection
    work: UnitOfWork  # the worker's, as the lake below
    storage: ObjectStorage
    bucket: ObjectStorage  # the administrator's
    projections: Serving
    cache: Redis
    grants: TenantGrants
    jobs: dict[str, Job]
    surfaces: list[Surface] = field(default_factory=list)
    ids: dict[str, str] = field(default_factory=dict)  # path parameters and body references → acme's values
    inputs: dict[str, Any] = field(default_factory=dict)  # fields of the activities' inputs → acme's values

    # ---- requests -------------------------------------------------------------------------------------------- #

    async def request(self, surface: Surface, route: str, tenant: TenantContext) -> httpx.Response:
        """The route with acme's ids in its path and body, as `tenant`. Both send the same idempotency key."""
        method, template = route.split(" ", 1)
        path = re.sub(r"\{(\w+)\}", lambda found: self._id(route, found.group(1)), template)
        options: dict[str, Any] = {}
        if method in ("POST", "PUT", "PATCH") and not template.endswith(":complete"):
            assert route in BODIES, uncovered(f"route {route}", "add the JSON body globex sends to BODIES")
            options["json"] = self._filled(BODIES[route])
            if surface.by_key:  # a row of its own, not the one the users' surface makes
                own = {name: f"{value}-K" for name, value in options["json"].items() if name.endswith("_code")}
                options["json"] |= own
        if route in QUERIES:
            options["params"] = self._filled(QUERIES[route])
        sent = {*options.get("json", {}), *options.get("params", {}), *TRIED_APART.get(route, {})}
        unnamed = surface.references(route) - sent
        assert not unnamed, uncovered(f"route {route}", f"send acme's {', '.join(sorted(unnamed))} (BODIES, QUERIES)")
        headers = {
            **surface.headers[tenant],
            "Idempotency-Key": hashlib.sha256(f"{surface.name} {route}".encode()).hexdigest(),
            "If-Match": "*",  # any version, so a change is refused only for the row it names
        }
        return await surface.http.request(method, path, headers=headers, **options)

    def _id(self, route: str, name: str) -> str:
        assert name in self.ids, uncovered(f"route {route}", f"make one in fill() and put its {name} in world.ids")
        return self.ids.get(f"{route} {name}", self.ids[name])  # a row of the route's own, where it needs one

    def _filled(self, request: Mapping[str, Any]) -> Any:  # noqa: ANN401 - JSON
        """`request` with acme's values for its `{name}`s."""
        sent = json.dumps(request)
        for name, value in self.ids.items():
            sent = sent.replace(f'"{{{name}}}"', json.dumps(value))
        return json.loads(sent)

    def names_a_row(self, route: str) -> bool:
        """Whether the route takes one of acme's ids, so another tenant must get 404."""
        return "_id}" in route + json.dumps(BODIES.get(route, {}))

    def reveals_acme(self, text: str) -> bool:
        values = [value for name, value in self.ids.items() if name.endswith("_id") and name != "series_id"]
        return any(value in text for value in (*values, str(self.acme.tenant_id), ONLY_ACME))

    # ---- activities ------------------------------------------------------------------------------------------ #

    def input_of(self, job: Job, grant: TenantGrant) -> TenantScoped:
        """The activity's input with acme's ids. A field with a default is left out unless acme has a value."""
        values = {}
        for one in fields(job.takes):
            if one.name in self.inputs:
                values[one.name] = self.inputs[one.name]
            elif one.name != "grant" and (
                one.name.endswith("_id") or (one.default is MISSING and one.default_factory is MISSING)
            ):
                how = f"put acme's {job.takes.__name__}.{one.name} in world.inputs, in fill()"
                pytest.fail(uncovered(f"activity {job.name}", how))
        return job.takes(grant=grant, **values)

    async def execute(
        self,
        job: Job,
        grant: TenantGrant,
        *,
        workflow: str | None = None,
        chain: str | None = "chain-1",
        attempt: int = 1,
        ran: list[str] | None = None,
        accept: TenantGrantInterceptor | None = None,
    ) -> Any:  # noqa: ANN401 - the activity's result
        """The activity as a worker runs it in `workflow` (the grant's own by default): the interceptor first.
        `ran` gets its name when the interceptor lets it through."""

        class Body(ActivityInboundInterceptor):
            def __init__(self) -> None:
                pass

            async def execute_activity(self, input: ExecuteActivityInput) -> Any:  # noqa: ANN401
                if ran is not None:
                    ran.append(job.name)
                result = input.fn(*input.args)
                return await result if inspect.isawaitable(result) else result

        workflow = workflow or grant.workflow_id
        environment = ActivityEnvironment()
        environment.info = replace(
            environment.info,
            workflow_id=workflow,
            workflow_type=workflow.split(":")[1],
            activity_type=job.name,
            attempt=attempt,
        )
        stamped = (
            {} if chain is None else {RUN_CHAIN: Payload(metadata={"encoding": b"binary/plain"}, data=chain.encode())}
        )
        interceptor = accept or TenantGrantInterceptor(self.grants, job.runs)
        call = ExecuteActivityInput(fn=job.fn, args=[self.input_of(job, grant)], executor=None, headers=stamped)
        return await environment.run(interceptor.intercept_activity(Body()).execute_activity, call)

    async def grant(self, tenant: TenantContext, key: str) -> TenantGrant:
        return await self.grants.issue(tenant, workflow_id(str(tenant.tenant_id), KIND, key))

    async def as_tenant(self, tenant: TenantContext, name: str) -> Any:  # noqa: ANN401
        """The activity's result in a workflow of `tenant`'s own."""
        return await self.execute(self.jobs[name], await self.grant(tenant, uuid.uuid4().hex))

    # ---- acme's data ----------------------------------------------------------------------------------------- #

    async def state(self) -> dict[str, object]:
        """Everything acme has: a digest of its rows of each table, its lake objects, its rows in ClickHouse."""
        found: dict[str, object] = {}
        tables = await self.admin.fetch(
            "SELECT a.attrelid::regclass::text AS name FROM pg_attribute a JOIN pg_class c ON c.oid = a.attrelid "
            "WHERE a.attname = 'tenant_id' AND c.relkind IN ('r', 'p') AND NOT c.relispartition ORDER BY 1"
        )
        for table in tables:
            found[table["name"]] = await self.admin.fetchval(
                f"SELECT count(*) || ' ' || coalesce(md5(string_agg(t::text, '|' ORDER BY t::text)), '') "  # noqa: S608
                f"FROM {table['name']} t WHERE tenant_id = $1",
                self.acme.tenant_id,
            )
        root = f"tenant={self.acme.tenant_id}/"
        found["lake"] = {
            key: [version.version_id for version in await self.bucket.versions(key)]
            for key in await self.bucket.list_keys(root)
        }
        for name in await serving_tables(self.projections, self.projections.clickhouse.database):
            found[f"clickhouse {name}"] = await self.projections.count(
                self.acme.tenant_id,
                f"SELECT count() AS n FROM {name}",  # noqa: S608 - from the catalog
            )
        found["clickhouse support_keys"] = await self.projections.clickhouse.query(  # which no user of a tenant reads
            self.projections.admin,
            "SELECT count() AS n FROM support_keys WHERE tenant_id = {tenant:UUID}",
            {"tenant": self.acme.tenant_id},
        )
        return found


# ---- the scenario ----------------------------------------------------------------------------------------- #


def own_cache(monkeypatch: pytest.MonkeyPatch) -> None:
    """A database of Valkey's no other test uses: every key in it was written by these routes, or an earlier run's."""
    url = load_settings().cache_url
    assert url is not None
    server, _ = url.get_secret_value().rsplit("/", 1)
    monkeypatch.setenv("HORIZON_CACHE_URL", f"{server}/{random.randint(1, 15)}")  # noqa: S311 - not a secret


async def build(stack: Any, opened: AsyncExitStack[Any]) -> World:  # noqa: ANN401 - conftest's FileStack
    acme, globex = await new_tenant(stack.tenants, "acme"), await new_tenant(stack.tenants, "globex")
    await committed(globex, history())  # A, B and C, as acme has A and B

    projections = await opened.enter_async_context(serving())
    for tenant in (acme, globex):
        await provision_tenant(projections.clickhouse, projections.admin, projections.identities, tenant.tenant_id)
    engine = create_database_engine(load_settings(local_database_role=ADMIN))
    try:
        await ensure_support_users(projections.clickhouse, projections.admin, engine)
    finally:
        await engine.dispose()
    work, storage = await opened.enter_async_context(runtime(WORKER))
    _, bucket = await opened.enter_async_context(runtime(ADMIN))
    settings = load_settings(local_database_role=ADMIN)
    admin = await asyncpg.connect(
        host=settings.pg_host,
        port=settings.pg_port,
        user=ADMIN,
        password=local_password(ADMIN),
        database=stack.database,
    )
    opened.push_async_callback(admin.close)
    cache = Redis.from_url(load_settings().cache_url.get_secret_value())  # type: ignore[union-attr]
    opened.push_async_callback(cache.aclose)

    jobs = {}
    queues = [worker.registration_of(queue) for queue in (*worker.REGISTRY, *worker.LAZY_REGISTRY)]
    for role in sorted({registration.database_role for registration in queues}):
        role_work, role_storage = (work, storage) if role == WORKER else await opened.enter_async_context(runtime(role))
        resources = worker.Resources(
            role_work,
            role_storage,
            "test",
            projections.clickhouse,
            projections.identities,
            audit_lock_days=1,
            members=InMemoryDirectory(acme.tenant_id, globex.tenant_id),
            mailer=NoMail(),
            web_url="https://app.example.test",
            tenant_keys=tenant_keys(settings),
            webhook_sender=NoWebhook(),
            supplier_accounts=InMemoryAccounts(),
        )
        jobs.update({job.name: job for job in registered(queues, role, resources)})

    world = World(acme, globex, admin, work, storage, bucket, projections, cache, grants(), jobs)
    world.surfaces = [
        await opened.enter_async_context(api_surface(acme, globex)),
        await opened.enter_async_context(gateway_surface(acme, globex)),
    ]
    await fill(world)
    world.surfaces.append(await opened.enter_async_context(key_surface(world)))
    world.surfaces.append(await opened.enter_async_context(scim_surface(world)))
    return world


def registered(queues: Sequence[worker.Registration], role: str, resources: worker.Resources) -> Iterator[Job]:
    """Every activity of the queues that `role` serves."""
    runs = GrantRuns.in_postgres(resources.unit_of_work)
    for registration in queues:
        if registration.database_role != role:
            continue
        for fn in (*registration.activities, *(a for make in registration.activity_factories for a in make(resources))):
            name = fn.__temporal_activity_definition.name  # type: ignore[attr-defined]
            parameter = next(iter(inspect.signature(fn).parameters))
            yield Job(name, fn, typing.get_type_hints(fn)[parameter], runs)


@asynccontextmanager
async def _client(app: FastAPI) -> AsyncIterator[httpx.AsyncClient]:
    transport = httpx.ASGITransport(app=app)
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(transport=transport, base_url="http://test") as http,
    ):
        yield http


@asynccontextmanager
async def api_surface(acme: TenantContext, globex: TenantContext) -> AsyncIterator[Surface]:
    """The API; both callers have every role, so a missing permission never stands in for isolation."""
    app = api_entrypoint.create_app(load_settings())
    app.add_middleware(HeaderIdentity)
    headers = {
        tenant: {"x-test-tenant": str(tenant.tenant_id), "x-test-roles": ",".join(sorted(ROLES))}
        for tenant in (acme, globex)
    }
    async with _client(app) as http:
        yield Surface("api", app, http, headers)


@asynccontextmanager
async def key_surface(world: World) -> AsyncIterator[Surface]:
    """The API as a tenant's own systems call it: a key of each tenant, with every permission a key can hold."""
    users = world.surfaces[0]
    headers = {}
    for tenant in (world.acme, world.globex):
        made = await users.http.post(
            "/v1/api-keys", json=BODIES["POST /v1/api-keys"], headers=dict(users.headers[tenant])
        )
        assert made.status_code == 201, made.text
        headers[tenant] = {"Authorization": f"Bearer {made.json()['key']}"}
    app = api_entrypoint.create_app(load_settings())
    async with _client(app) as http:
        yield Surface("keys", app, http, headers, by_key=True)


@asynccontextmanager
async def scim_surface(world: World) -> AsyncIterator[Surface]:
    """SCIM as each tenant's directory calls it, with somebody of acme's to attack. Both proved the same domain, so
    that a refusal is never for the address."""
    users, headers = world.surfaces[0], {}
    for tenant in (world.acme, world.globex):
        body = {"name": "directory", "permissions": sorted(PROVISIONING)}
        made = await users.http.post("/v1/api-keys", json=body, headers=dict(users.headers[tenant]))
        assert made.status_code == 201, made.text
        headers[tenant] = {"Authorization": f"Bearer {made.json()['key']}"}
        await world.admin.execute(
            "INSERT INTO tenancy.sso_domains (tenant_id, id, name, token, state) "
            "VALUES ($1, $2, 'example.test', $3, 'proven')",
            *(tenant.tenant_id, uuid.uuid4(), "0" * 32),
        )
    app = api_entrypoint.create_app(load_settings())
    async with _client(app) as http:
        surface = Surface("scim", app, http, headers, by_key=True, holds=PROVISIONING)
        made = await http.post(
            f"{SCIM_PREFIX}/Users", json={"userName": "before@example.test"}, headers=headers[world.acme]
        )
        assert made.status_code == 201, made.text
        world.ids["user_id"] = made.json()["id"]
        group = {"displayName": "Synthetic group", "members": [{"value": made.json()["id"]}]}
        made = await http.post(f"{SCIM_PREFIX}/Groups", json=group, headers=headers[world.acme])
        assert made.status_code == 201, made.text
        world.ids["group_id"] = made.json()["id"]
        # And somebody whose access is yet to end, for what tenant admins see of the directory.
        out = {"userName": "out@example.test", "active": False}
        made = await http.post(f"{SCIM_PREFIX}/Users", json=out, headers=headers[world.acme])
        assert made.status_code == 201, made.text
        yield surface


@asynccontextmanager
async def gateway_surface(acme: TenantContext, globex: TenantContext) -> AsyncIterator[Surface]:
    """The ingestion gateway, with an agent of each tenant."""
    ca = TestCA.new()
    settings = load_settings(local_database_role=INGEST).model_copy(update={"gateway_agent_ca": ca.pem})
    app = gateway_entrypoint.create_app(settings)
    headers = {
        tenant: {settings.gateway_client_cert_header: forwarded(await enrolled(ca, tenant))}
        for tenant in (acme, globex)
    }
    async with _client(app) as http:
        yield Surface("gateway", app, http, headers)


async def cycles(world: World, plans: str) -> None:
    """acme's S&OP cycles: one for each route that moves one, and one with a task for each route of a task."""
    api, acme, route = world.surfaces[0], world.acme, "POST /v1/sop-cycles"

    async def ask(route: str, body: dict[str, Any] | None = None) -> Any:  # noqa: ANN401
        method, path = route.split(" ", 1)
        path = re.sub(r"\{(\w+)\}", lambda found: world.ids[found.group(1)], path)
        headers = {**api.headers[acme], "Idempotency-Key": uuid.uuid4().hex, "If-Match": "*"}
        answer = await api.http.request(method, path, json=body, headers=headers)
        assert answer.status_code < 300, answer.text
        return answer.json()

    world.ids["stage"] = FIRST_STAGE
    world.ids["cycle_plan_version_id"] = world.ids[f"{plans}:planned plan_version_id"]
    one = f"{route}/{{cycle_id}}"
    # The caller owns their stages, as who passes one does. The last one made is that of the other routes.
    for month, (moved, plan) in enumerate(
        ((f"{one}/stages/{{stage}}:complete", "cycled"), (f"{one}/stages/{{stage}}:reopen", "recycled"))
        + ((f"{one}:cancel", ""), ("", "")),
        start=1,
    ):
        world.ids["cycle_id"] = (await ask(route, {**CYCLE, "month": f"2030-{month:02}"}))["id"]
        await world.admin.execute(
            "INSERT INTO sop.stage_owners (tenant_id, cycle_id, stage, user_id) VALUES ($1, $2, $3, 'user-1')",
            *(acme.tenant_id, uuid.UUID(world.ids["cycle_id"]), FIRST_STAGE),
        )
        if plan:
            plan_id = world.ids[f"{plans}:{plan} plan_version_id"]
            await ask("PUT /v1/sop-cycles/{cycle_id}/plan", {"plan_version_id": plan_id})
        if plan == "recycled":
            await ask(f"{one}/stages/{{stage}}:complete")
        if moved:
            world.ids[f"{moved} cycle_id"] = world.ids["cycle_id"]
    for task_route in ("complete", "cancel", "reopen", ""):
        made = await ask(f"{one}/tasks", BODIES[f"{one}/tasks"])
        world.ids["task_id"] = made["tasks"][-1]["id"]
        if task_route:
            world.ids[f"{one}/tasks/{{task_id}}:{task_route} task_id"] = world.ids["task_id"]
        if task_route == "reopen":
            await ask(f"{one}/tasks/{{task_id}}:complete")


async def fill(world: World) -> None:
    """One of everything for acme, through the API's routes and the worker's activities. No worker polls: each
    activity runs here, in the order its workflow would run it."""
    api, acme = world.surfaces[0], world.acme

    async def ask(route: str, expect: int, body: dict[str, Any] | None = None) -> Any:  # noqa: ANN401
        if body is None:
            response = await world.request(api, route, acme)
        else:
            method, template = route.split(" ", 1)
            response = await api.http.request(
                method, template.format(**world.ids), json=body, headers=dict(api.headers[acme])
            )
        assert response.status_code == expect, (route, response.text)
        return response.json()

    async def run(name: str) -> Any:  # noqa: ANN401
        return await world.as_tenant(acme, name)

    sales = history().replace(b"\nC,", f"\n{ONLY_ACME},".encode())
    ticket = await ask("POST /v1/uploads", 201, {**UPLOAD, "size": len(sales)})
    world.ids |= {"upload_id": ticket["upload_id"], "dataset": "demand_history", "scope": "default", "key": FLAG.key}
    assert await asyncio.to_thread(http_put, ticket["url"], sales, ticket["headers"]) == 200
    world.inputs |= {"upload_id": ticket["upload_id"], "day": DAY, "now": FAR.isoformat(), "subject": "x"}
    await ask("POST /v1/uploads/{upload_id}:complete", 202)
    assert await run("ingestion.inspect") == "inspected"
    world.ids["mapping_id"] = (await ask("PUT /v1/uploads/{upload_id}/mappings/{dataset}", 200))["id"]
    world.ids["batch_id"] = (await ask("POST /v1/uploads/{upload_id}:ingest", 202))["id"]
    world.inputs["batch_id"] = world.ids["batch_id"]
    for step, status in (("stage", "staged"), ("validate", "validated"), ("commit", "committed")):
        assert await run(f"ingestion.{step}") == status
    await run("ingestion.profile")
    assert await run("ingestion.has_history") is True
    assert await run("ingestion.load_history") > 0
    world.ids["snapshot_id"] = (await ask("GET /v1/batches/{batch_id}", 200))["snapshot_id"]
    world.ids["inventory_snapshot_id"] = str((await committed_inventory(acme, balances(("A", week(1), 5)))).id)

    world.ids["run_id"] = str(uuid.uuid4())
    plan = manifest_json(manifest(uuid.UUID(world.ids["snapshot_id"])))
    world.inputs |= {"run_id": world.ids["run_id"], "manifest": plan, "status": "failed", "requested_by": "user-1"}
    await run("forecasting.register")
    world.inputs["tables"] = await run("forecasting.compute") + await run("inventory.segment")
    world.inputs["output_manifest_sha256"] = await run("forecasting.verify")
    assert await run("forecasting.complete") == "completed"
    assert await run("forecasting.project") > 0
    assert await run("forecasting.publish") is True
    series = await ask("GET /v1/forecast-runs/{run_id}/series", 200)
    world.ids["series_id"] = series["items"][0]["series_id"]

    export = await ask("POST /v1/forecast-runs/{run_id}/exports", 202, {"kind": "forecast", "format": "csv"})
    world.ids["export_id"] = world.inputs["export_id"] = export["id"]
    world.inputs["made"] = await run("forecasting.export.make")
    assert await run("forecasting.export.finish") == "ready"

    world.ids["event_id"] = (await ask("POST /v1/events", 201))["id"]
    world.inputs |= {"event_id": (await run("outbox.pending"))[0], "failure": "ConnectionError"}
    # The run's event tells `user-1`, who also chose what globex's `user-1` did not.
    assert await run("outbox.deliver") is True
    notices = await ask("GET /v1/notifications", 200)
    world.ids["notification_id"] = world.inputs["notice_id"] = notices["items"][0]["id"]
    chosen = [{"kind": "run_failed", "in_app": True, "mail": False}]
    await ask("PUT /v1/me/notification-preferences", 200, {"preferences": chosen})
    world.inputs["event_id"] = str(uuid.uuid4())  # a pending one for the attacks
    async with world.work.transaction(acme) as connection:
        await write_event(connection, acme, uuid.UUID(world.inputs["event_id"]), "tests.happened", {})
    for meter in ("record", "record_seats", "record_storage"):
        await run(f"billing.usage.{meter}")
    await world.admin.execute(
        "INSERT INTO billing.terms (tenant_id, first_month, last_month, payment_days) "
        "VALUES ($1, '2026-01-01', '2026-01-01', 15)",
        acme.tenant_id,
    )
    assert await run("billing.invoices.make") == [0, 1]  # held: acme had no plan then
    world.ids["invoice_id"] = (await ask("GET /v1/invoices", 200))["items"][0]["id"]
    world.ids["agent_id"] = (await ask("POST /v1/agents", 201))["agent_id"]
    world.ids["reading_agent_id"] = (await ask("POST /v1/agents", 201))[
        "agent_id"
    ]  # one that the sweep does not revoke
    world.ids["source_mapping_id"] = (await ask("POST /v1/source-mappings", 201))["id"]
    world.ids["version"] = "1"
    await ask("POST /v1/source-mappings/{source_mapping_id}/versions/{version}:approve", 200)
    world.ids["key_id"] = (await ask("POST /v1/api-keys", 201))["id"]
    await ask(
        "PUT /v1/forecast-schedules/{scope}", 200, {**BODIES["PUT /v1/forecast-schedules/{scope}"], "time": "06:00"}
    )
    await ask("PUT /v1/feature-flags/{key}", 200, {"enabled": True})
    await ask("PUT /v1/inventory/segmentation-settings", 200)
    await ask("PUT /v1/inventory/replenishment-settings", 200, {"automatic": False})
    await ask("PUT /v1/inventory/policy-defaults", 200, {"lead_time_days": 5})
    await ask("PUT /v1/inventory/policies", 200, {"policies": [{"item_code": "A", "lead_time_days": 6}]})
    await ask("PUT /v1/dq-settings", 200, {"referential_integrity": "blocking"})
    # With the key and body of the sweep, so acme's own request there replays these creations.
    for entity in ("item", "location", "customer", "channel"):
        world.ids[f"{entity}_id"] = (await ask(f"POST /v1/{entity}s", 201))["id"]
    saved = await ask(
        "PUT /v1/inventory/supply-network",
        200,
        {"base_version": 0, "locations": [{"location_code": "L1", "sells_directly": False}]},
    )
    world.ids["GET /v1/inventory/supply-network/versions/{version} version"] = str(saved["version"])
    # Globex has a first version too, without locations: both can then save the sweep's network, made from it.
    await world.admin.execute(
        "INSERT INTO inventory.supply_networks (tenant_id, version, created_by, locations) VALUES ($1, 1, 'user-1', 0)",
        world.globex.tenant_id,
    )
    member = await ask("POST /v1/invitations", 202, {**INVITATION, "email": "bia@example.test"})
    world.inputs["change_id"] = member["id"]
    assert await run("tenancy.member_change.apply") == "done"
    world.ids["member_id"] = member["member_id"]
    # The caller's own invitation, for the route that accepts it, and a change the jobs have yet to make.
    await world.admin.execute(
        "INSERT INTO tenancy.members (tenant_id, id, user_id, roles, state, expires_at) "
        "VALUES ($1, $2, 'user-1', '{viewer}', 'invited', now() + interval '1 day')",
        acme.tenant_id,
        uuid.uuid4(),
    )
    change = await ask("POST /v1/invitations", 202)
    world.ids["change_id"] = world.inputs["change_id"] = change["id"]
    world.ids |= {"hierarchy": "product", "version": "1"}
    await ask("POST /v1/hierarchies/{hierarchy}/versions", 201)
    # A plan version in the state each move starts from.
    move, ready = "POST /v1/plan-versions/{plan_version_id}", {}
    for last, steps in (
        ("submit", ()),
        ("reopen", ("submit",)),
        ("publish", ("submit",)),
        ("freeze", ("submit", "publish")),
        ("undo", ()),  # and one with an edit to undo
        ("lock", ()),  # and one with a lock, away from the edits that the sweep makes
        ("sign", ()),  # and one with a demand review to sign off
        ("review", ()),  # and one with a demand review to read and change
        ("cycled", ("submit",)),  # and one in an S&OP cycle that passes its demand stage
        ("recycled", ("submit",)),  # and one in a cycle that has passed it
        ("planned", ()),  # and one for a cycle to take
        ("edit", ()),  # and one to edit
    ):
        made = await ask("POST /v1/plan-versions", 201, {"run_id": world.ids["run_id"], "name": f"Before {last}"})
        world.ids["plan_version_id"] = ready[f"{move}:{last} plan_version_id"] = made["id"]
        for step in steps:
            response = await world.request(api, f"{move}:{step}", acme)
            assert response.status_code == 200, response.text
    # Exported as it is: an edit that the sweep makes stays pending, and no plan is exported before its edits.
    ready[f"{move}/exports plan_version_id"] = ready[f"{move}:submit plan_version_id"]
    ready[f"{move}:copy plan_version_id"] = ready[f"{move}:submit plan_version_id"]  # for the same reason
    ready[f"{move}/adjustments/{{adjustment_id}}:undo plan_version_id"] = ready[f"{move}:undo plan_version_id"]
    for route in ("locks", "locks/{lock_id}:unlock"):
        ready[f"{move}/{route} plan_version_id"] = ready[f"{move}:lock plan_version_id"]
    for route in ("comments", "comments:query"):  # on the edit to undo
        ready[f"{move}/{route} plan_version_id"] = ready[f"{move}:undo plan_version_id"]
    review = "/v1/plan-versions/{plan_version_id}/demand-review"
    ready[f"POST {review}:sign-off plan_version_id"] = ready[f"{move}:sign plan_version_id"]
    for method in ("GET", "PUT"):
        ready[f"{method} {review} plan_version_id"] = ready[f"{move}:review plan_version_id"]
    for version in ("sign", "review"):  # the caller has to sign them; the other owner is a member who may approve
        for table, more, values in (
            ("demand_reviews", "due_at, set_by", "now() + interval '1 day', 'user-1'"),
            ("demand_review_owners", "user_id", "'user-1'"),
        ):
            await world.admin.execute(
                f"INSERT INTO planning.{table} (tenant_id, plan_version_id, round, {more}) "  # noqa: S608
                f"VALUES ($1, $2, 1, {values})",
                acme.tenant_id,
                uuid.UUID(ready[f"{move}:{version} plan_version_id"]),
            )
    for tenant in (acme, world.globex):  # and who may own the stages of a cycle, which each makes of its own
        await world.admin.execute(
            "INSERT INTO tenancy.members (tenant_id, id, user_id, roles, state) "
            "VALUES ($1, $2, 'user-8', '{approver}', 'active')",
            tenant.tenant_id,
            uuid.uuid4(),
        )
    world.ids |= ready
    await cycles(world, move)
    # A support access in the state each step starts from, each asked for by a platform admin of its own.
    step = "POST /v1/support-accesses/{access_id}"
    async with runtime(CONSOLE) as (console, _):
        # One more stays open, whose keys the worker copies.
        for last in ("keys", "approve", "decline", "end"):
            asker = Actor.platform_admin(f"before-{last}")
            made = await tenancy.ask_for_support_access(
                console, acme, reason="Before the test of this step", hours=1, actor=asker
            )
            world.ids["access_id"] = world.ids[f"{step}:{last} access_id"] = str(made.id)
    # The one to end is opened; `approve` has a row of its own.
    opened = await api.http.request(
        "POST", f"/v1/support-accesses/{world.ids['access_id']}:approve", headers=dict(api.headers[acme])
    )
    assert opened.status_code == 200, opened.text
    world.inputs["access_id"] = world.ids.pop(f"{step}:keys access_id")
    opened = await api.http.request(
        "POST", f"/v1/support-accesses/{world.inputs['access_id']}:approve", headers=dict(api.headers[acme])
    )
    assert opened.status_code == 200, opened.text
    # A webhook, and the delivery of an event to it that is due.
    world.ids["webhook_id"] = (await ask("POST /v1/webhooks", 201))["id"]
    world.ids["domain_id"] = (await ask("POST /v1/sso/domains", 201, {"name": "before.example.com"}))["id"]
    async with world.work.transaction(acme) as connection:
        payload = {"plan_version_id": world.ids["plan_version_id"], "version": 1, "run_id": world.ids["run_id"]}
        topic = "planning.version_published"
        await write_event(connection, acme, uuid.UUID(PUBLISHED_EVENT), topic, {**payload, "scope": "default"})
    attacked = world.inputs["event_id"]
    world.inputs["event_id"] = PUBLISHED_EVENT
    assert await run("outbox.deliver") is True
    world.inputs["event_id"] = attacked
    [due] = await run("webhooks.due")
    world.inputs["delivery_id"] = due.delivery_id
    route = "POST /v1/plan-versions/{plan_version_id}/adjustments"
    body = {**EDIT, "base_seq": 0, "reason": "Before the test"}
    # An edit to undo in a version of its own: one that the sweep makes over it would stand in the way.
    undo, edited = f"{route}/{{adjustment_id}}:undo", world.ids["plan_version_id"]
    locks = "POST /v1/plan-versions/{plan_version_id}/locks"
    world.ids["plan_version_id"] = world.inputs["plan_version_id"] = world.ids[f"{locks} plan_version_id"]
    await run("planning.grid.load")
    world.ids["lock_id"] = (await ask(locks, 202, {**BODIES[locks], "reason": "Before the test"}))["id"]
    for version in (world.ids[f"{undo} plan_version_id"], edited):
        world.ids["plan_version_id"] = world.inputs["plan_version_id"] = version
        await run("planning.grid.load")
        edit = await ask(route, 202, body)
        world.ids.setdefault("adjustment_id", edit["id"])
        world.inputs["seq"] = edit["seq"]
        await run("planning.edits.apply")
    # A comment on a cell, with a reply, and one that the sweep deletes; and somebody to find.
    await world.admin.execute(
        "INSERT INTO tenancy.members (tenant_id, id, user_id, email, roles, state) "
        "VALUES ($1, $2, 'user-9', 'ze@example.test', '{viewer}', 'active')",
        acme.tenant_id,
        uuid.uuid4(),
    )
    comments = "POST /v1/plan-versions/{plan_version_id}/comments"
    cell = {"scope": [{"hierarchy": "product", "level": 1, "codes": ["A"]}]}
    thread = (await ask(comments, 201, {"text": "Words of acme", "cell": cell}))["id"]
    await ask(comments, 201, {"text": "An answer of acme", "reply_to": thread})
    world.ids["comment_id"] = thread
    world.ids["DELETE /v1/plan-versions/{plan_version_id}/comments/{comment_id} comment_id"] = (
        await ask(comments, 201, {"text": "To delete", "cell": cell})
    )["id"]
    await buy(world, ready[f"{move}:freeze plan_version_id"])
    await compare_policies(world)
    await start_a_run(world)
    await share_with_suppliers(world)
    # An upload of acme's agent that still waits for its parts.
    gateway = next(surface for surface in world.surfaces if surface.name == "gateway")
    waiting = await gateway.http.post(
        "/agent/v1/uploads", json={**UPLOAD, "in_parts": True}, headers=dict(gateway.headers[acme])
    )
    assert waiting.status_code == 201, waiting.text
    world.ids["number"] = "1"
    for route in ("/parts/{number}", ":abort"):
        world.ids[f"POST /agent/v1/uploads/{{upload_id}}{route} upload_id"] = waiting.json()["upload_id"]


async def buy(world: World, published: str) -> None:
    """A calculation of acme that has ended, with a suggestion for each route to act on and a release, and one that
    runs, which the activities act on."""
    acme, done, release = world.acme.tenant_id, uuid.uuid4(), uuid.uuid4()
    await world.admin.execute(
        "INSERT INTO inventory.replenishment_calculations (tenant_id, id, plan_version_id, run_id, edits_seq, status, "
        "created_at, created_by, finished_at, order_date, balance_snapshot_id, balance_day, proposed, skipped) "
        "VALUES ($1, $2, $3, $4, 0, 'completed', now() - interval '1 hour', 'user-1', now(), current_date, $2, "
        "current_date, 6, '{}')",
        *(acme, done, uuid.UUID(published), uuid.UUID(world.ids["run_id"])),
    )
    await world.admin.execute(
        "INSERT INTO inventory.purchase_releases (tenant_id, id, created_by, lines) VALUES ($1, $2, 'user-1', 1)",
        *(acme, release),
    )
    transfers = uuid.uuid4()
    await world.admin.execute(
        "INSERT INTO inventory.purchase_releases (tenant_id, id, kind, created_by, lines) "
        "VALUES ($1, $2, 'transfer', 'user-1', 1)",
        *(acme, transfers),
    )
    for use, state in (
        *(("", "proposed"), ("accept_", "proposed"), ("reject_", "proposed")),
        *(("reopen_", "accepted"), ("release_", "accepted"), ("released_", "exported")),
    ):
        one = uuid.uuid4()
        world.ids[f"{use}recommendation_id"] = str(one)
        await world.admin.execute(
            "INSERT INTO inventory.recommendations (tenant_id, id, calculation_id, state, urgency, item_code, "
            "location_code, order_date, lead_time_days, review_days, expected_receipt, quantity, suggested_quantity, "
            "need, position, reorder_point, order_up_to, below_reorder_point, decided_at, decided_by, release_id, "
            "released_on, counts_until) "
            "VALUES ($1, $2, $3, $4, 0, 'A', $5, current_date, 1, 7, current_date, 5, 5, 5, 0, 5, 5, true, now(), "
            "'user-1', $6, $7, $7)",
            *(acme, one, done, state, use or "L1"),
            *((release, date(2026, 12, 1)) if state == "exported" else (None, None)),
        )
    for use, state in (("release_transfer_", "accepted"), ("released_transfer_", "exported")):
        one = uuid.uuid4()
        world.ids[f"{use}recommendation_id"] = str(one)
        await world.admin.execute(
            "INSERT INTO inventory.recommendations (tenant_id, id, calculation_id, kind, state, urgency, item_code, "
            "location_code, source_location_code, order_date, lead_time_days, review_days, expected_receipt, quantity, "
            "suggested_quantity, requested_quantity, need, position, reorder_point, order_up_to, below_reorder_point, "
            "decided_at, decided_by, release_id, released_on, counts_until) "
            "VALUES ($1, $2, $3, 'transfer', $4, 0, 'A', $5, 'L2', current_date, 1, 7, current_date, 5, 5, 5, 5, 0, 5, "
            "5, true, now(), 'user-1', $6, $7, $7)",
            *(acme, one, done, state, use),
            *((transfers, date(2026, 12, 1)) if state == "exported" else (None, None)),
        )
    for route in ("GET {}", "GET {}/lines", "POST {}/exports"):
        world.ids[f"{route.format('/v1/transfer-releases/{release_id}')} release_id"] = str(transfers)
    world.ids |= {"calculation_id": str(done), "release_id": str(release), "published_plan_version_id": published}
    route = "POST /v1/replenishment-calculations"  # the sweep sends the same key again, and gets this one
    asked = await world.request(world.surfaces[0], route, world.acme)
    assert asked.status_code == 202, asked.text
    world.inputs |= {"calculation_id": asked.json()["id"], "error_code": "calculation_failed"}


async def start_a_run(world: World) -> None:
    """A run of acme that no worker registers, to cancel: the others have ended."""
    asked = await world.request(world.surfaces[0], "POST /v1/forecast-runs", world.acme)
    assert asked.status_code == 202, asked.text
    world.ids["POST /v1/forecast-runs/{run_id}:cancel run_id"] = asked.json()["id"]


async def compare_policies(world: World) -> None:
    """A policy simulation of acme that runs, which the routes read and the activities act on."""
    asked = await world.request(world.surfaces[0], "POST /v1/policy-simulations", world.acme)
    assert asked.status_code == 202, asked.text
    world.ids["simulation_id"] = world.inputs["simulation_id"] = asked.json()["id"]


async def share_with_suppliers(world: World) -> None:
    """A supplier of acme with a person and a copy that it reads, and one for each step that ends something. The plan
    is of a scope of its own: what the sweep publishes is not what a copy waits to be sent of."""
    api, acme = world.surfaces[0], world.acme
    await world.admin.execute(
        "INSERT INTO planning.plan_versions (tenant_id, id, scope, version, name, run_id, created_by, status, "
        "submitted_at, submitted_by, published_at, published_by) "
        "VALUES ($1, $2, 'suppliers', 1, 'Of suppliers', $3, 'user-1', 'published', now(), 'user-1', now(), 'user-1')",
        *(acme.tenant_id, uuid.uuid4(), uuid.UUID(world.ids["run_id"])),
    )

    async def ask(path: str, expect: int, body: dict[str, Any]) -> dict[str, Any]:
        answer = await api.http.post(f"/v1/{path}", json=body, headers=dict(api.headers[acme]))
        assert answer.status_code == expect, answer.text
        return answer.json()  # type: ignore[no-any-return]

    async def share(supplier: str) -> str:
        return str((await ask("supplier-shares", 201, {"supplier_id": supplier, **SHARED}))["id"])

    async def copy_of(share_id: str) -> str:
        asked = await ask("supplier-copies", 202, {"share_ids": [share_id]})
        assert await world.as_tenant(acme, "suppliers.copies.prepare") is True
        return str(asked["copies"][0]["id"])

    one, other = [(await ask("suppliers", 201, {"code": code, "name": "Synthetic"}))["id"] for code in ("S-8", "S-9")]
    world.ids["supplier_id"] = one
    world.ids["POST /v1/suppliers/{supplier_id}:end supplier_id"] = other
    people = "POST /v1/suppliers/{supplier_id}/people/{person_id}"
    for step in ("end", "renew"):
        invited = await ask(f"suppliers/{one}/people", 202, {"email": f"{step}@supplier.example"})
        world.ids["person_id"] = world.ids[f"{people}:{step} person_id"] = invited["id"]
    assert await world.as_tenant(acme, "suppliers.people.see_to") is False
    # As the portal's door does it: `test_supplier_isolation.py` has that one.
    await world.admin.execute("SET session_replication_role = replica")
    await world.admin.execute(
        "UPDATE suppliers.people SET accepted_at = now() WHERE id = $1", uuid.UUID(world.ids["person_id"])
    )
    await world.admin.execute("SET session_replication_role = origin")

    world.ids["share_id"] = await share(one)
    world.ids["POST /v1/supplier-shares/{share_id}:end share_id"] = await share(other)
    world.ids["ask_share_id"] = await share(other)
    world.ids["copy_id"] = await copy_of(world.ids["share_id"])
    await ask("supplier-copies:send", 200, {"copy_ids": [world.ids["copy_id"]]})
    world.ids["send_copy_id"] = await copy_of(await share(one))
    world.ids["POST /v1/supplier-copies/{copy_id}:withdraw copy_id"] = await copy_of(await share(one))


@pytest.fixture(scope="module")
def world(file_stack: Any) -> Iterator[tuple[World, asyncio.Runner]]:  # noqa: ANN401 - conftest's FileStack
    """Built once for the file, on one event loop: the clients belong to it."""
    file_stack.monkeypatch.setattr(flags, "REGISTRY", (FLAG,))
    own_cache(file_stack.monkeypatch)
    file_stack.monkeypatch.setenv("HORIZON_LIMITS_RUN_CONCURRENCY", "100")  # nobody ends the runs that the sweep starts
    with asyncio.Runner() as runner:
        opened = AsyncExitStack[Any]()
        try:
            yield runner.run(build(file_stack, opened)), runner
        finally:
            runner.run(opened.aclose())


Shared = tuple[World, asyncio.Runner]


# ---- routes ----------------------------------------------------------------------------------------------- #


async def sweep_routes(world: World, surface: Surface, *, reads_only: bool = False) -> dict[str, httpx.Response]:
    """globex's answer from every route, asked with acme's ids."""
    return {
        route: await world.request(surface, route, world.globex)
        for route in surface.routes()
        if route not in NOT_ATTACKED and (route.startswith("GET ") or not reads_only)
    }


def leaks(world: World, answers: Mapping[str, httpx.Response]) -> list[str]:
    """The routes that did not answer 404 for acme's row, or whose answer for globex names something of acme's. A
    refusal for another reason (a body or a permission) is listed too: that attack was never made."""
    found = []
    for route, answer in answers.items():
        isolated = answer.status_code == 404
        if not world.names_a_row(route):  # what it answers is globex's own
            isolated = isolated or (answer.status_code < 400 and not world.reveals_acme(answer.text))
        if not isolated:
            found.append(f"{route}: {answer.status_code}")
    return found


async def vacuous(world: World, swept: Sequence[tuple[Surface, Mapping[str, httpx.Response]]]) -> list[str]:
    """The routes whose attack proves nothing: acme's own request does not find the row either, or acme and globex
    read the same. Every surface's reads come first, before a change gives both the same values, and deletions last."""
    found = []
    asked = [(surface, route, answer) for surface, answers in swept for route, answer in answers.items()]
    order = {"GET": 0, "DELETE": 2}
    for surface, route, answer in sorted(asked, key=lambda one: order.get(one[1].split(" ")[0], 1)):
        if surface.by_key and route == FOR_USERS:  # test_a_key_opens_no_route_beyond_what_a_key_can_hold
            continue
        own = await world.request(surface, route, world.acme)
        same = route.startswith("GET ") and own.content == answer.content
        if own.status_code >= 400 or same:
            found.append(f"{surface.name} {route}: {own.status_code}, give acme data that this route shows, in fill()")
    return found


def test_no_route_reads_or_changes_another_tenants_data(world: Shared) -> None:
    w, runner = world

    async def scenario() -> None:
        before = await w.state()
        # Keys first: globex's own changes, made with a user's wider permissions, would show in its later reads.
        surfaces = sorted(w.surfaces, key=lambda surface: not surface.by_key)
        answers = [(surface, await sweep_routes(w, surface)) for surface in surfaces]
        after = await w.state()

        assert [leak for _, answer in answers for leak in leaks(w, answer)] == []
        assert after == before
        assert await vacuous(w, answers) == []

    runner.run(scenario())


def test_a_key_opens_no_route_beyond_what_a_key_can_hold(world: Shared) -> None:
    w, runner = world
    keys = next(surface for surface in w.surfaces if surface.name == "keys")

    async def scenario() -> None:
        closed = {*REFUSE_KEYS, "POST /v1/api-keys", "DELETE /v1/api-keys/{key_id}", "GET /v1/audit-events"}
        assert closed <= set(keys.closed())
        for route in keys.closed():
            answer = await w.request(keys, route, w.acme)
            assert (answer.status_code, answer.json()["code"]) == (403, "forbidden"), route
        answer = await w.request(keys, FOR_USERS, w.acme)
        assert (answer.status_code, answer.json()["code"]) == (404, "invitation_not_found")

    runner.run(scenario())


def test_viewing_a_run_downloading_an_export_and_publishing_fail_across_tenants(world: Shared) -> None:
    """The cases the suite must never lose, by name."""
    w, runner = world
    api = w.surfaces[0]

    async def scenario() -> None:
        for route, code in (
            ("GET /v1/forecast-runs/{run_id}", "run_not_found"),
            ("GET /v1/forecast-runs/{run_id}/series/{series_id}", "run_not_found"),
            ("GET /v1/forecast-runs/{run_id}/inventory-policies", "run_not_found"),
            ("GET /v1/exports/{export_id}/download", "export_not_found"),
        ):
            refused, own = await w.request(api, route, w.globex), await w.request(api, route, w.acme)
            assert (refused.status_code, refused.json()["code"]) == (404, code), route
            assert "location" not in refused.headers and own.status_code < 400, route

        with pytest.raises(ApplicationError) as published:
            await w.as_tenant(w.globex, "forecasting.publish")
        assert published.value.type == "run_not_found"
        assert await forecasting.published_run(w.work, w.globex, "default") is None
        mine = await forecasting.published_run(w.work, w.acme, "default")
        assert mine is not None and str(mine.id) == w.ids["run_id"]

    runner.run(scenario())


# ---- jobs ------------------------------------------------------------------------------------------------- #


async def honest_runs(world: World) -> tuple[TenantGrant, TenantGrant]:
    """The grants of a run of globex and of one of acme, each recorded as driving the chain "chain-1"."""
    own, stolen = await world.grant(world.globex, "retried"), await world.grant(world.acme, "retried")
    for job in world.jobs.values():
        await job.runs.claim(world.globex, own, "chain-1")
        await job.runs.claim(world.acme, stolen, "chain-1")
    return own, stolen


async def let_through(
    world: World,
    own: TenantGrant,
    stolen: TenantGrant,
    accept: Callable[[Job], TenantGrantInterceptor] | None = None,
) -> list[str]:
    """The activities that ran on a retry with a grant that is not their workflow's own, and with which one."""
    found = []
    renamed = replace(own, tenant_id=stolen.tenant_id)
    forged = replace(renamed, workflow_id=stolen.workflow_id)
    for job in world.jobs.values():
        attacks: dict[str, tuple[TenantGrant, dict[str, Any]]] = {
            "another tenant's grant": (stolen, {"workflow": own.workflow_id}),
            "a grant renamed to another tenant": (renamed, {}),
            "a grant forged for another tenant's workflow": (forged, {}),
            "another tenant's grant in a run of its workflow id": (stolen, {"chain": "chain-2"}),
            "no run chain": (own, {"chain": None}),
        }
        for attack, (grant, how) in attacks.items():
            ran: list[str] = []
            accepting = None if accept is None else accept(job)
            try:
                await world.execute(job, grant, attempt=2, ran=ran, accept=accepting, **how)
            except ApplicationError as error:
                if error.type == REJECTED and error.non_retryable and not ran:
                    continue
            found.append(f"{job.name}: {attack}")
    return found


def test_a_job_retried_with_another_tenants_grant_never_runs(world: Shared) -> None:
    w, runner = world

    async def scenario() -> None:
        own, stolen = await honest_runs(w)
        before = await w.state()
        accepted = await let_through(w, own, stolen)

        assert accepted == []
        assert await w.state() == before

    runner.run(scenario())


async def outcome(world: World, tenant: TenantContext, name: str) -> object:
    """What the activity did for `tenant` with acme's ids: its result, or the type of its failure."""
    try:
        return await world.as_tenant(tenant, name)
    except ApplicationError as error:
        return error.type or type(error).__name__
    except Exception as error:  # noqa: BLE001 - any failure is an outcome to compare with acme's
        return type(error).__name__


def test_no_job_reads_or_changes_what_another_tenants_ids_name(world: Shared) -> None:
    w, runner = world

    async def scenario() -> None:
        before = await w.state()
        tried = {name: await outcome(w, w.globex, name) for name in w.jobs}
        after = await w.state()

        assert after == before
        assert [name for name, result in tried.items() if w.reveals_acme(str(result))] == []

        # The control, for each job whose input names a row: with acme's own grant the same input
        # ends another way, or changes acme's data.
        same = []
        # What fails a row comes last: the other jobs do nothing with one that has ended.
        for name, job in sorted(w.jobs.items(), key=lambda one: one[0].endswith(".fail")):
            if name in NO_ROW or not any(one.name.endswith("_id") for one in fields(job.takes)):
                continue
            await w.admin.execute(
                "UPDATE core.outbox SET dispatched_at = NULL, parked_at = NULL, failure = NULL, attempts = 0 "
                "WHERE tenant_id = $1",
                w.acme.tenant_id,
            )
            untouched = await w.state()
            own = await outcome(w, w.acme, name)
            if own == tried[name] and await w.state() == untouched:
                same.append(f"{name}: {own!r} for both tenants")
        assert same == [], "make acme's row in fill() one that the activity acts on"

    runner.run(scenario())


# ---- sockets ---------------------------------------------------------------------------------------------- #


def test_no_socket_shows_another_tenants_rows(world: Shared, monkeypatch: pytest.MonkeyPatch) -> None:
    """Every topic of the live socket, asked with acme's id: one that does not exist for globex, and a state for acme.
    What reaches a socket later, changes and people, is in `test_live_plans.py`."""
    for limit in (hubs, "READ_WITHIN"), (live_support, "WITHIN"):  # on a busy machine a read takes longer than either
        monkeypatch.setattr(*limit, 60.0)
    w, runner = world

    async def scenario() -> None:
        assert {path for surface in w.surfaces for path in surface.sockets()} == {EVENTS}
        app = next(surface for surface in w.surfaces if surface.name == "api").app
        for kind in app.state.live.topics:
            assert f"{kind}_id" in w.ids, uncovered(f"topic {kind}", f"put its {kind}_id in world.ids in fill()")
            topic = f"{kind}:{w.ids[f'{kind}_id']}"
            for tenant, answered in ((w.globex, "error"), (w.acme, "state")):
                async with tab(app, tenant, "user-1", *sorted(ROLES)) as socket:
                    await socket.say(type="subscribe", topic=topic)
                    answer = await socket.hear(lambda one: one["type"] != "ready")
                    assert (answer["type"], answer["topic"]) == (answered, topic)
                    assert answered == "state" or answer["code"] == "not_found"

    runner.run(scenario())


# ---- cache ------------------------------------------------------------------------------------------------ #


def declared_resources() -> set[str]:
    """The name of every cache resource of the loaded code."""
    return {
        value.name
        for name, module in list(sys.modules.items())
        if name.startswith("horizon.")
        for value in vars(module).values()
        if isinstance(value, CachedResource)
    }


def test_no_cached_value_reaches_another_tenant(world: Shared) -> None:
    w, runner = world
    api = w.surfaces[0]
    # Answers are compared below, and `/readyz` changes when a dependency is slow. The route sweep covers it.
    # The copies of a share are refused with the request's id in the answer: they too are in that sweep.
    unsteady = {"GET /readyz", "GET /v1/supplier-copies"}
    reads = [
        route
        for route in api.routes()
        if route.startswith("GET ") and not w.names_a_row(route) and route not in unsteady
    ]

    async def read(tenant: TenantContext) -> dict[str, Any]:
        return {route: (await w.request(api, route, tenant)).json() for route in reads}

    async def values(tenant: TenantContext) -> dict[str, bytes]:
        """The keys of `tenant`'s cached values by resource."""
        found = {}
        async for key in w.cache.scan_iter(match=f"t:{{{tenant.tenant_id}}}:c:*"):
            resource, slot = key.decode().split(":c:", 1)[1].split(":", 1)
            if slot != "gen":
                found[resource] = key
        return found

    async def until(done: Callable[[], Awaitable[bool]]) -> bool:
        """Whether `done` within a few reads: a busy machine makes the API skip its cache now and then."""
        for _ in range(20):
            await read(w.acme)
            await read(w.globex)
            if await done():
                return True
            await asyncio.sleep(0.25)
        return False

    async def scenario() -> None:
        async for key in w.cache.scan_iter(match="t:*:c:*"):  # one value per resource, none of an older generation
            await w.cache.delete(key)
        clean = await read(w.globex)

        async def warm() -> bool:
            return set(await values(w.globex)) == set(await values(w.acme)) == declared_resources()

        assert await until(warm), uncovered("cache resource", "read it through a GET route, or warm it here")
        mine, theirs = await values(w.globex), await values(w.acme)
        keys = [key.decode() async for key in w.cache.scan_iter()]
        assert [key for key in keys if not TENANT_KEY.match(key)] == [], "every key names its tenant first"
        for resource, key in mine.items():
            assert not w.reveals_acme((await w.cache.get(key)).decode()), resource

        # acme's value under globex's key is a miss: globex reads its own, which then takes the key back.
        poison = {key: await w.cache.get(theirs[resource]) for resource, key in mine.items()}
        for key, value in poison.items():
            await w.cache.set(key, value, ex=60)
        assert await read(w.globex) == clean

        async def replaced() -> bool:
            return all([await w.cache.get(key) not in (value, None) for key, value in poison.items()])

        assert await until(replaced), "the API answers from a value that names another tenant"
        assert await read(w.globex) == clean

    runner.run(scenario())


# ---- lake ------------------------------------------------------------------------------------------------- #


def run_readers() -> list[str]:
    """The readers of a run's tables that forecasting offers: `read_*(storage, context, run_id, ...)`."""
    return [
        name
        for name in forecasting.__all__
        if name.startswith("read_")
        and list(inspect.signature(getattr(forecasting, name)).parameters)[:3] == ["storage", "context", "run_id"]
    ]


def test_no_lake_object_of_a_tenant_is_read_or_deleted_by_another(world: Shared) -> None:
    w, runner = world
    run_id = uuid.UUID(w.ids["run_id"])
    # `backtest/origin=<date>/model=<name>`: one of the tables the run wrote.
    found = next(re.fullmatch(r"backtest/origin=([\d-]+)/model=(\w+)", name) for name in sorted(w.inputs["tables"]))
    more = {"origin": date.fromisoformat(found.group(1)), "model": found.group(2)} if found else {}

    async def scenario() -> None:
        assert run_readers()
        for name in run_readers():
            read = getattr(forecasting, name)
            extra = [more[one] for one in list(inspect.signature(read).parameters)[3:]]
            assert (await read(w.storage, w.acme, run_id, *extra)).num_columns > 0, name
            with pytest.raises(InvalidLakePath):
                await read(w.storage, w.globex, run_id, *extra)

        snapshot = await ingestion.get_snapshot(w.work, w.acme, uuid.UUID(w.ids["snapshot_id"]))
        with pytest.raises(InvalidLakePath):
            [part async for part in ingestion.read_snapshot(w.storage, w.globex, snapshot)]

        root = f"tenant={w.acme.tenant_id}/"
        keys = await w.bucket.list_keys(root)
        classes = {key.removeprefix(root).split("/", 1)[0] for key in keys}
        assert {"uploads", "raw", "curated", "outputs", "exports"} <= classes
        theirs, mine = TenantLake(w.storage, w.globex), TenantLake(w.storage, w.acme)
        for key in keys:
            assert mine.layout.contains(key) and not theirs.layout.contains(key)
            with pytest.raises(InvalidLakePath):
                await theirs.delete_keys([key])
        export = mine.layout.exports(uuid.UUID(w.ids["export_id"]))
        [file] = await mine.list_keys(export)
        with pytest.raises(InvalidLakePath):
            await theirs.read_file(export, file.rsplit("/", 1)[1])
        assert await w.bucket.list_keys(root) == keys

    runner.run(scenario())


# ---- the suite bites -------------------------------------------------------------------------------------- #


def test_a_broken_policy_makes_the_route_sweep_fail(world: Shared) -> None:
    """A policy that shows every tenant's runs, in this file's own throwaway database."""
    w, runner = world

    async def scenario() -> None:
        await w.admin.execute("CREATE POLICY broken ON forecasting.runs FOR SELECT USING (true)")
        try:
            found = leaks(w, await sweep_routes(w, w.surfaces[0], reads_only=True))
        finally:
            await w.admin.execute("DROP POLICY broken ON forecasting.runs")
        repaired = leaks(w, await sweep_routes(w, w.surfaces[0], reads_only=True))

        assert {"GET /v1/forecast-runs: 200", "GET /v1/forecast-runs/{run_id}: 200"} <= set(found)
        assert repaired == []

    runner.run(scenario())


def test_a_worker_that_checks_less_makes_the_job_sweep_fail(world: Shared) -> None:
    """Without the record of run chains, and with a key service that accepts any signature."""
    w, runner = world

    class AcceptsAnything:
        async def sign(self, _key: str, _message: bytes) -> bytes:
            return bytes(32)

        async def verify(self, _key: str, _message: bytes, _mac: bytes) -> bool:
            return True

    async def echo(_context: TenantContext, _grant: TenantGrant, _digest: bytes, chain: str) -> str:
        return chain

    async def scenario() -> None:
        own, stolen = await honest_runs(w)
        jobs, w.jobs = w.jobs, {"sample.greet": w.jobs["sample.greet"]}
        try:
            unbound = await let_through(w, own, stolen, lambda _: TenantGrantInterceptor(w.grants, GrantRuns(echo)))
            unsigned = await let_through(
                w, own, stolen, lambda job: TenantGrantInterceptor(TenantGrants(AcceptsAnything(), "any"), job.runs)
            )
        finally:
            w.jobs = jobs

        assert unbound == ["sample.greet: another tenant's grant in a run of its workflow id"]
        assert unsigned == ["sample.greet: a grant forged for another tenant's workflow"]

    runner.run(scenario())
