"""The `worker` runtime role: registers the workflows of its task queue and shuts down gracefully."""

from __future__ import annotations

import asyncio
import hashlib
from dataclasses import dataclass, field
from pathlib import Path
from types import SimpleNamespace

import pytest

from horizon.core.auditing import audited_actions
from horizon.core.clickhouse import ClickHouse
from horizon.core.db_roles import IDENTITY
from horizon.core.platform.object_storage import ObjectNotFound, ObjectStorage
from horizon.core.workflows.conventions import DEFAULT_TASK_QUEUE
from horizon.core.workflows.grant_runs_purge import GrantRunsPurgeWorkflow
from horizon.core.workflows.sample import SampleWorkflow, greet
from horizon.entrypoints.worker import LAZY_REGISTRY, REGISTRY, Resources, main, ready_file, registration_of, serve
from horizon.modules.ingestion import api as ingestion
from horizon.modules.notifications import api as notifications
from horizon.modules.tenancy import api as tenancy
from horizon.modules.tenancy.workflows.members_sync import MembersSyncWorkflow
from horizon.modules.trials import api as trials
from horizon.modules.webhooks import api as webhooks


def test_the_default_task_queue_runs_the_sample() -> None:
    registration = REGISTRY[DEFAULT_TASK_QUEUE]

    assert SampleWorkflow in registration.workflows
    assert greet in registration.activities


def test_only_the_identity_queue_holds_the_members_client() -> None:
    queues = [*REGISTRY, *LAZY_REGISTRY]
    managing = [queue for queue in queues if registration_of(queue).manages_members]

    assert managing == [tenancy.IDENTITY_TASK_QUEUE]
    registration = REGISTRY[tenancy.IDENTITY_TASK_QUEUE]
    assert (registration.database_role, registration.uses_lake) == (IDENTITY, False)
    with pytest.raises(RuntimeError, match="members client"):
        registration.activity_factories[0](Resources(None, None))  # type: ignore[arg-type]


def test_only_the_identity_queue_compares_members() -> None:
    queues = [*REGISTRY, *LAZY_REGISTRY]
    assert [queue for queue in queues if MembersSyncWorkflow in registration_of(queue).workflows] == [
        tenancy.IDENTITY_TASK_QUEUE
    ]


def test_only_the_notifications_queue_sends_mail() -> None:
    queues = [*REGISTRY, *LAZY_REGISTRY]

    assert [queue for queue in queues if registration_of(queue).sends_mail] == [notifications.NOTIFICATIONS_TASK_QUEUE]
    with pytest.raises(RuntimeError, match="mail server"):
        REGISTRY[notifications.NOTIFICATIONS_TASK_QUEUE].activity_factories[0](Resources(None, None))  # type: ignore[arg-type]


def test_only_the_webhooks_queue_calls_customers_and_it_holds_nothing_else() -> None:
    queues = [*REGISTRY, *LAZY_REGISTRY]

    assert [queue for queue in queues if registration_of(queue).sends_webhooks] == [webhooks.WEBHOOKS_TASK_QUEUE]
    registration = REGISTRY[webhooks.WEBHOOKS_TASK_QUEUE]
    assert (registration.uses_lake, registration.sends_mail, registration.manages_members) == (False, False, False)
    with pytest.raises(RuntimeError, match="tenants' keys"):
        registration.activity_factories[0](Resources(None, None))  # type: ignore[arg-type]


def test_the_default_task_queue_runs_the_purge_of_expired_grant_records() -> None:
    registration = REGISTRY[DEFAULT_TASK_QUEUE]
    resources = SimpleNamespace(unit_of_work=None)
    built = [made for factory in registration.activity_factories for made in factory(resources)]  # type: ignore[arg-type]

    assert GrantRunsPurgeWorkflow in registration.workflows
    assert "grant_runs.purge" in {getattr(made, "__temporal_activity_definition").name for made in built}  # noqa: B009


@dataclass
class _FakeWorker:
    events: list[str] = field(default_factory=list)
    _stopped: asyncio.Event = field(default_factory=asyncio.Event)

    async def run(self) -> None:
        self.events.append("running")
        await self._stopped.wait()
        self.events.append("drained")  # Temporal's run() returns once running activities finish

    async def shutdown(self) -> None:
        self.events.append("shutdown requested")
        self._stopped.set()


def test_a_stop_signal_drains_running_work_then_returns() -> None:
    async def scenario() -> list[str]:
        worker, stop = _FakeWorker(), asyncio.Event()
        serving = asyncio.create_task(serve(worker, stop))
        await asyncio.sleep(0)
        stop.set()
        await asyncio.wait_for(serving, timeout=2)
        return worker.events

    assert asyncio.run(scenario()) == ["running", "shutdown requested", "drained"]


def test_a_worker_that_fails_stops_the_process() -> None:
    class _Broken:
        async def run(self) -> None:
            raise RuntimeError("lost the server")

        async def shutdown(self) -> None:
            raise AssertionError("not reached")

    with pytest.raises(RuntimeError, match="lost the server"):
        asyncio.run(serve(_Broken(), asyncio.Event()))


def test_the_worker_refuses_to_start_without_temporal_settings(
    deployed: None, capsys: pytest.CaptureFixture[str]
) -> None:
    assert main([]) != 0
    assert "HORIZON_TEMPORAL_ADDRESS" in capsys.readouterr().err


def test_an_unknown_task_queue_is_refused(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit):
        main(["--task-queue", "nope"])


@pytest.mark.whole
def test_every_registered_input_is_tenant_scoped() -> None:
    import inspect
    import typing

    from horizon.core.workflows.conventions import TenantScoped

    def first_parameter(function: object) -> type:
        hints = typing.get_type_hints(function)
        name = next(iter(inspect.signature(function).parameters))  # type: ignore[arg-type]
        return hints[name]  # type: ignore[no-any-return]

    for queue, registration in REGISTRY.items():
        for workflow_class in registration.workflows:
            run = next(m for m in vars(workflow_class).values() if hasattr(m, "__temporal_workflow_run"))
            assert issubclass(first_parameter_after_self(run), TenantScoped), (queue, workflow_class)
        for activity in registration.activities:
            assert issubclass(first_parameter(activity), TenantScoped), (queue, activity)


@pytest.mark.whole
def test_every_activity_says_what_it_leaves_in_the_audit_log() -> None:
    unmarked = [
        (queue, activity)
        for queue, registration in REGISTRY.items()
        for activity in registration.activities
        if audited_actions(activity) is None
    ]
    assert unmarked == [], "mark it audited(actions) or not_audited(reason), from horizon.core.auditing"


def first_parameter_after_self(method: object) -> type:
    import inspect
    import typing

    hints = typing.get_type_hints(method)
    name = list(inspect.signature(method).parameters)[1]  # type: ignore[arg-type]
    return hints[name]  # type: ignore[no-any-return]


def test_the_first_signal_stops_gracefully_and_the_second_gets_its_default_back() -> None:
    import signal

    from horizon.entrypoints.worker import _stop_on_signals

    saved = {sig: signal.getsignal(sig) for sig in (signal.SIGTERM, signal.SIGINT)}

    async def scenario() -> object:
        stop = asyncio.Event()
        _stop_on_signals(stop)
        signal.raise_signal(signal.SIGINT)
        await asyncio.wait_for(stop.wait(), timeout=2)
        return signal.getsignal(signal.SIGINT)

    try:
        assert asyncio.run(scenario()) is signal.default_int_handler
    finally:
        for sig, handler in saved.items():
            signal.signal(sig, handler)


def test_the_worker_takes_its_concurrency_from_settings(monkeypatch: pytest.MonkeyPatch) -> None:
    import horizon.entrypoints.worker as worker_module
    from horizon.core.settings import load_settings

    monkeypatch.setenv("HORIZON_WORKER_MAX_CONCURRENT_ACTIVITIES", "7")
    monkeypatch.setenv("HORIZON_WORKER_MAX_CONCURRENT_WORKFLOW_TASKS", "3")
    built: dict[str, object] = {}

    async def fake_connect(_settings: object, **_: object) -> str:
        return "client"

    class _Built:
        def __init__(self, client: object, **kwargs: object) -> None:
            built.update(kwargs, client=client)

    async def no_serve(_worker: object, _stop: object) -> None:
        return None

    monkeypatch.setattr(worker_module, "connect", fake_connect)
    monkeypatch.setattr(worker_module, "Worker", _Built)
    monkeypatch.setattr(worker_module, "serve", no_serve)

    asyncio.run(worker_module.run_worker(load_settings(), DEFAULT_TASK_QUEUE))

    assert built["max_concurrent_activities"] == 7
    assert built["max_concurrent_workflow_tasks"] == 3
    assert built["activity_executor"]._max_workers == 7  # type: ignore[attr-defined]  # one thread per slot
    assert built["task_queue"] == DEFAULT_TASK_QUEUE


def test_a_failure_to_start_is_logged_as_json_and_exits_non_zero(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    import json

    import horizon.entrypoints.worker as worker_module

    async def unreachable(_settings: object, _queue: str) -> None:
        raise ConnectionError("temporal unreachable")

    monkeypatch.setattr(worker_module, "run_worker", unreachable)
    monkeypatch.setenv("HORIZON_OTLP_ENDPOINT", "")  # main configures telemetry for the whole process

    assert main([]) == 1
    lines = [json.loads(line) for line in capsys.readouterr().out.splitlines() if line.startswith("{")]
    (failure,) = [line for line in lines if line["level"] == "error"]
    assert failure["message"] == "worker failed" and "ConnectionError" in failure["exception"]


def test_the_worker_stops_at_start_when_its_grant_key_is_unusable(monkeypatch: pytest.MonkeyPatch) -> None:
    import horizon.entrypoints.worker as worker_module
    from horizon.core.grants import TenantGrants
    from horizon.core.platform.key_service import KeyServiceError
    from horizon.core.settings import load_settings

    async def unusable(_self: TenantGrants) -> None:
        raise KeyServiceError("AccessDeniedException")

    async def unreachable(_settings: object) -> None:
        raise AssertionError("connected before checking the grant key")

    monkeypatch.setattr(TenantGrants, "check_key", unusable)
    monkeypatch.setattr(worker_module, "connect", unreachable)

    with pytest.raises(KeyServiceError):
        asyncio.run(worker_module.run_worker(load_settings(), DEFAULT_TASK_QUEUE))


def test_the_worker_refuses_to_start_without_a_grant_key(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("HORIZON_ENVIRONMENT", "staging")
    monkeypatch.setenv("HORIZON_TEMPORAL_ADDRESS", "temporal.internal:7233")
    monkeypatch.setenv("HORIZON_TEMPORAL_NAMESPACE", "horizon-staging")
    monkeypatch.setenv("HORIZON_TEMPORAL_TLS_CERT", "cert")
    monkeypatch.setenv("HORIZON_TEMPORAL_TLS_KEY", "key")

    assert main([]) == 2
    assert "HORIZON_GRANT_KEY" in capsys.readouterr().err


@pytest.mark.parametrize(("setting", "expected"), [("100", ingestion.MAX_CONCURRENT_FILES), ("2", 2)])
def test_the_ingest_worker_takes_few_files_at_once(
    monkeypatch: pytest.MonkeyPatch, setting: str, expected: int
) -> None:
    """Each activity holds a file in memory: the queue's own limit holds, and a lower setting still applies."""
    from horizon.core.settings import load_settings
    from horizon.entrypoints import worker as worker_module

    monkeypatch.setenv("HORIZON_WORKER_MAX_CONCURRENT_ACTIVITIES", setting)
    built: dict[str, object] = {}

    async def nothing(*_: object, **__: object) -> None:
        return None

    monkeypatch.setattr(worker_module, "connect", nothing)
    monkeypatch.setattr(worker_module, "Worker", lambda _client, **options: built.update(options))
    monkeypatch.setattr(worker_module, "serve", nothing)

    asyncio.run(worker_module.run_worker(load_settings(), ingestion.INGEST_TASK_QUEUE))

    assert built["max_concurrent_activities"] == expected


def test_the_ingest_task_queue_runs_the_upload_workflows_with_resources() -> None:
    registration = REGISTRY[ingestion.INGEST_TASK_QUEUE]

    assert set(registration.workflows) == {*ingestion.WORKFLOWS, *trials.WORKFLOWS}
    assert registration.activities == ()
    assert registration.activity_factories == [ingestion.worker_activities, trials.worker_activities]


def test_the_worker_connects_with_the_telemetry_runtime(monkeypatch: pytest.MonkeyPatch) -> None:
    import horizon.entrypoints.worker as worker_module
    from horizon.core.settings import load_settings

    connected: list[object] = []

    async def fake_connect(_settings: object, **kwargs: object) -> str:
        connected.append(kwargs.get("runtime"))
        return "client"

    async def nothing(*_: object, **__: object) -> None:
        return None

    monkeypatch.setattr(worker_module, "build_runtime", lambda _settings: "runtime")
    monkeypatch.setattr(worker_module, "connect", fake_connect)
    monkeypatch.setattr(worker_module, "Worker", lambda _client, **_options: None)
    monkeypatch.setattr(worker_module, "serve", nothing)

    asyncio.run(worker_module.run_worker(load_settings(), DEFAULT_TASK_QUEUE))

    assert connected == ["runtime"]


def test_the_worker_configures_telemetry_as_the_worker_role(monkeypatch: pytest.MonkeyPatch) -> None:
    import logging
    from types import SimpleNamespace

    import horizon.entrypoints.worker as worker_module

    handler = logging.NullHandler()
    roles: list[str] = []
    handlers: list[object] = []

    def fake_telemetry(_settings: object, role: str) -> SimpleNamespace:
        roles.append(role)
        return SimpleNamespace(log_handler=handler, force_flush=lambda: None)

    async def nothing(*_: object) -> None:
        return None

    monkeypatch.setattr(worker_module, "configure_telemetry", fake_telemetry)
    monkeypatch.setattr(
        worker_module, "configure_logging", lambda **options: handlers.extend(options["extra_handlers"])
    )
    monkeypatch.setattr(worker_module, "run_worker", nothing)

    assert main([]) == 0
    assert (roles, handlers) == (["worker"], [handler])


@pytest.mark.slow
@pytest.mark.whole
def test_the_forecast_queues_load_only_when_served() -> None:
    import subprocess
    import sys

    from horizon.entrypoints.worker import (
        FORECAST_COMPUTE_QUEUE,
        FORECAST_TASK_QUEUE,
        PROJECTION_QUEUE,
        registration_of,
    )
    from horizon.modules.forecasting import api as forecasting
    from horizon.modules.ingestion import api as ingestion
    from horizon.modules.inventory import api as inventory
    from horizon.modules.inventory.workflows.simulation import SIMULATION_COMPUTE_QUEUE, SIMULATION_TASK_QUEUE
    from horizon.modules.suppliers import api as suppliers

    assert (FORECAST_TASK_QUEUE, FORECAST_COMPUTE_QUEUE, PROJECTION_QUEUE) == (
        forecasting.FORECAST_TASK_QUEUE,
        forecasting.FORECAST_COMPUTE_QUEUE,
        forecasting.PROJECTION_TASK_QUEUE,
    )
    projection = registration_of(PROJECTION_QUEUE)
    assert projection.activity_factories[:2] == [forecasting.projection_activities, ingestion.projection_activities]
    # And the grid of a plan version, the purchase calculations and the copies for suppliers, which read ClickHouse too.
    assert len(projection.activity_factories) == 5
    assert projection.activity_factories[3] == inventory.replenishment_activities
    assert projection.activity_factories[4] == suppliers.copy_activities
    assert {inventory.ReplenishmentWorkflow, suppliers.SupplierCopiesWorkflow} <= set(projection.workflows)
    assert projection.max_concurrent_activities == forecasting.LOADS_AT_ONCE
    runs = registration_of(FORECAST_TASK_QUEUE)
    assert runs.activity_factories == [forecasting.worker_activities, inventory.simulation_activities]
    assert inventory.PolicySimulationWorkflow in runs.workflows
    assert (SIMULATION_TASK_QUEUE, SIMULATION_COMPUTE_QUEUE) == (FORECAST_TASK_QUEUE, FORECAST_COMPUTE_QUEUE)
    compute = registration_of(FORECAST_COMPUTE_QUEUE)
    assert compute.activity_factories == [forecasting.compute_activities, inventory.compute_activities]
    assert compute.max_concurrent_activities == 1
    # A worker image without the ml group still imports the worker for its other queues. (pyarrow imports numpy
    # when it is installed, so numpy is not the sign.)
    probe = (
        "import sys, horizon.entrypoints.worker; heavy = ('polars', 'statsforecast', 'horizon.ml', "
        "'horizon.modules.forecasting'); print(sorted(m for m in sys.modules if m.startswith(heavy)))"
    )
    loaded = subprocess.run([sys.executable, "-c", probe], capture_output=True, text=True, check=True)  # noqa: S603
    assert loaded.stdout.strip() == "[]"


@pytest.mark.whole
def test_every_forecast_activity_is_tenant_scoped_and_audited() -> None:
    import inspect
    import typing

    from horizon.core.workflows.conventions import TenantScoped
    from horizon.modules.forecasting import api as forecasting

    made = forecasting.ForecastActivities(None, None, "test")  # type: ignore[arg-type]
    for activity in (made.register, made.compute, made.verify, made.complete, made.projections, made.publish, made.end):
        hints = typing.get_type_hints(activity)
        first = next(iter(inspect.signature(activity).parameters))
        assert issubclass(hints[first], TenantScoped), activity
        assert audited_actions(activity) is not None, activity


def test_the_export_queue_runs_two_exports_per_process_with_tenant_scoped_audited_activities() -> None:
    import inspect
    import typing

    from horizon.core.workflows.conventions import TenantScoped
    from horizon.entrypoints.worker import FORECAST_EXPORT_QUEUE, registration_of
    from horizon.modules.forecasting import api as forecasting

    registration = registration_of(FORECAST_EXPORT_QUEUE)
    assert FORECAST_EXPORT_QUEUE == forecasting.EXPORT_TASK_QUEUE
    assert registration.max_concurrent_activities == 2
    (factory,) = registration.activity_factories
    for activity in factory(_ExportResources()):  # type: ignore[arg-type]  # never called
        hints = typing.get_type_hints(activity)
        first = next(iter(inspect.signature(activity).parameters))
        assert issubclass(hints[first], TenantScoped), activity
        assert audited_actions(activity) is not None, activity


def test_the_export_queue_reads_plans_with_the_workers_own_clients() -> None:
    from horizon.entrypoints.worker import FORECAST_EXPORT_QUEUE, registration_of
    from horizon.modules.planning import api as planning

    resources = _ExportResources()
    resources.unit_of_work, resources.clickhouse, resources.identities = object(), object(), object()
    (factory,) = registration_of(FORECAST_EXPORT_QUEUE).activity_factories
    make = factory(resources)[0]  # type: ignore[arg-type]  # never called
    rows = make.__self__._plan_rows

    assert rows.func is planning.read_plan_rows
    assert rows.args == (resources.unit_of_work, resources.clickhouse, resources.identities)


class _ExportResources:
    unit_of_work: object = None
    storage = None
    clickhouse: object = None
    identities: object = None
    code_version = "test"


# What each worker's Secret names in a deployed environment (docs/04-operations/workers.md §2), with synthetic values.
_COMMON = {
    "HORIZON_ENVIRONMENT": "staging",
    "HORIZON_PG_HOST": "postgres.example.test",
    "HORIZON_PG_PASSWORD": "synthetic",
    "HORIZON_TEMPORAL_ADDRESS": "temporal.example.test:7233",
    "HORIZON_TEMPORAL_NAMESPACE": "horizon-staging",
    "HORIZON_TEMPORAL_TLS_CERT": "synthetic",
    "HORIZON_TEMPORAL_TLS_KEY": "synthetic",
    "HORIZON_KEY_SERVICE": "aws-kms",
    "HORIZON_KMS_REGION": "sa-east-1",
    "HORIZON_GRANT_KEY": "alias/horizon-staging-grants",
    "HORIZON_TENANT_KEY_PATTERN": "alias/horizon-staging-tenant-{tenant_id}",
}
_LAKE = {"HORIZON_S3_ACCESS_KEY": "synthetic", "HORIZON_S3_SECRET_KEY": "synthetic"}
_CLICKHOUSE = {
    "HORIZON_CH_URL": "https://clickhouse.example.test:8443",
    "HORIZON_CH_KEY": "alias/horizon-staging-clickhouse",
}
_MAIL = {
    "HORIZON_SMTP_HOST": "mail.example.test",
    "HORIZON_SMTP_FROM": "no-reply@example.test",
    "HORIZON_SMTP_USER": "horizon",
    "HORIZON_SMTP_PASSWORD": "synthetic",
    "HORIZON_SMTP_STARTTLS": "true",
    "HORIZON_WEB_URL": "https://app.example.test/",
}
_MEMBERS = {"HORIZON_KEYCLOAK_MEMBERS_SECRET": "synthetic"}
_OWN: dict[str, tuple[str, dict[str, str]]] = {
    "horizon-default": ("worker_rt", {}),
    "horizon-billing": ("worker_rt", _LAKE | _CLICKHOUSE),
    "horizon-audit": ("audit_rt", _LAKE),
    "horizon-notifications": ("worker_rt", _MAIL),
    "horizon-webhooks": ("worker_rt", {}),
    "horizon-identity": ("identity_rt", _MEMBERS),
}
_SECRETS = [
    _LAKE,
    _CLICKHOUSE,
    _MAIL,
    _MEMBERS,
    {"HORIZON_CACHE_URL": "redis://:synthetic@cache.example.test:6379/0"},
    {"HORIZON_GATEWAY_AGENT_CA": "synthetic", "HORIZON_GATEWAY_AGENT_CA_KEY": "synthetic"},
    {"HORIZON_PLAN_KEY": "alias/horizon-staging-plans"},
    {"HORIZON_KEYCLOAK_PROVISIONER_SECRET": "synthetic"},
    {"HORIZON_CH_ADMIN_USER": "synthetic", "HORIZON_CH_ADMIN_PASSWORD": "synthetic"},
]


def _started(monkeypatch: pytest.MonkeyPatch, queue: str, variables: dict[str, str]) -> tuple[int, bool]:
    """The exit code of the deployed worker's process, and whether it got as far as running."""
    import horizon.entrypoints.worker as worker_module

    ran: list[str] = []

    async def run(_settings: object, task_queue: str) -> None:
        ran.append(task_queue)

    monkeypatch.setattr(worker_module, "run_worker", run)
    monkeypatch.setattr(
        worker_module, "configure_telemetry", lambda *_, **__: SimpleNamespace(log_handler=None, force_flush=None)
    )
    monkeypatch.setattr(worker_module, "configure_logging", lambda **_: None)
    for name, value in variables.items():
        monkeypatch.setenv(name, value)
    return main(["--task-queue", queue]), bool(ran)


@pytest.mark.parametrize("queue", _OWN)
def test_a_worker_starts_with_its_own_secret(deployed: None, monkeypatch: pytest.MonkeyPatch, queue: str) -> None:
    role, own = _OWN[queue]

    assert _started(monkeypatch, queue, _COMMON | own | {"HORIZON_PG_USER": role}) == (0, True)


@pytest.mark.parametrize(
    ("queue", "foreign"),
    [(queue, secret) for queue, (_, own) in _OWN.items() for secret in _SECRETS if not secret.items() <= own.items()],
    ids=lambda value: value if isinstance(value, str) else next(reversed(value)),
)
def test_a_worker_refuses_credentials_that_are_not_its_queues(
    deployed: None,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    queue: str,
    foreign: dict[str, str],
) -> None:
    role, own = _OWN[queue]

    assert _started(monkeypatch, queue, _COMMON | own | foreign | {"HORIZON_PG_USER": role}) == (2, False)
    error = capsys.readouterr().err
    assert any(name in error or name.removesuffix("USER") + "*" in error for name in foreign)
    assert not any(value in error for value in foreign.values())


@pytest.mark.parametrize("queue", _OWN)
def test_a_worker_refuses_another_queues_database_role(
    deployed: None, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], queue: str
) -> None:
    role, own = _OWN[queue]
    other = "api_rt" if role == "worker_rt" else "worker_rt"

    assert _started(monkeypatch, queue, _COMMON | own | {"HORIZON_PG_USER": other}) == (2, False)
    error = capsys.readouterr().err
    assert "HORIZON_PG_USER" in error and role in error and other not in error


def test_the_queues_with_a_worker_of_their_own_declare_what_they_hold() -> None:
    held = {
        queue: (registration.database_role, registration.uses_lake, registration.uses_clickhouse)
        for queue, registration in REGISTRY.items()
        if queue in _OWN
    }

    assert held == {
        queue: (role, _LAKE.items() <= own.items(), _CLICKHOUSE.items() <= own.items())
        for queue, (role, own) in _OWN.items()
    }


def test_the_default_worker_opens_no_lake(monkeypatch: pytest.MonkeyPatch) -> None:
    import horizon.entrypoints.worker as worker_module
    from horizon.core.settings import load_settings

    async def nothing(*_: object, **__: object) -> None:
        return None

    def opened(_settings: object) -> None:
        raise AssertionError("the default queue opens no lake and no ClickHouse")

    monkeypatch.setattr(worker_module, "connect", nothing)
    monkeypatch.setattr(worker_module, "Worker", lambda _client, **_options: None)
    monkeypatch.setattr(worker_module, "serve", nothing)
    monkeypatch.setattr(ObjectStorage, "from_settings", opened)
    monkeypatch.setattr(ClickHouse, "from_settings", opened)

    asyncio.run(worker_module.run_worker(load_settings(), DEFAULT_TASK_QUEUE))


def test_a_worker_is_ready_after_temporal_the_grant_key_and_the_database(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    import horizon.entrypoints.worker as worker_module
    from horizon.core.grants import TenantGrants
    from horizon.core.settings import load_settings

    ready = tmp_path / "ready"
    seen: list[tuple[str, bool]] = []

    class Connection:
        async def __aenter__(self) -> Connection:
            seen.append(("database", ready.exists()))
            if len(seen) == 3:
                raise ConnectionError("the database is down")
            return self

        async def __aexit__(self, *_: object) -> None: ...

        async def execute(self, _statement: object) -> None: ...

    class Engine:
        def connect(self) -> Connection:
            return Connection()

        async def dispose(self) -> None: ...

    async def check_key(_self: TenantGrants) -> None:
        seen.append(("grant key", ready.exists()))

    async def connect(_settings: object, **_: object) -> str:
        seen.append(("temporal", ready.exists()))
        return "client"

    async def serve_until_ready(_worker: object, _stop: object) -> None:
        async with asyncio.timeout(5):
            while not ready.exists():
                await asyncio.sleep(0)

    monkeypatch.setattr(worker_module, "ready_file", lambda _queue: ready)
    monkeypatch.setattr(worker_module, "READY_AFTER_SECONDS", 0)
    monkeypatch.setattr(worker_module, "READY_RETRY_SECONDS", 0)
    monkeypatch.setattr(worker_module, "create_database_engine", lambda _settings: Engine())
    monkeypatch.setattr(TenantGrants, "check_key", check_key)
    monkeypatch.setattr(worker_module, "connect", connect)
    monkeypatch.setattr(worker_module, "Worker", lambda _client, **_options: None)
    monkeypatch.setattr(worker_module, "serve", serve_until_ready)

    asyncio.run(worker_module.run_worker(load_settings(), DEFAULT_TASK_QUEUE))

    assert seen == [("grant key", False), ("temporal", False), ("database", False), ("database", False)]
    assert ready.exists()


def test_a_worker_that_ends_or_does_not_start_is_not_ready(
    deployed: None, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    import horizon.entrypoints.worker as worker_module

    ready = tmp_path / "ready"
    monkeypatch.setattr(worker_module, "ready_file", lambda _queue: ready)
    own = _COMMON | {"HORIZON_PG_USER": "worker_rt"}

    ready.touch()  # of a container that was killed
    assert _started(monkeypatch, "horizon-default", own | _LAKE) == (2, False)
    assert not ready.exists()

    async def lost(_settings: object, _queue: str) -> None:
        ready.touch()
        raise RuntimeError("lost the server")

    for name in _LAKE:
        monkeypatch.delenv(name)
    assert _started(monkeypatch, "horizon-default", own)[0] == 0
    monkeypatch.setattr(worker_module, "run_worker", lost)
    assert main(["--task-queue", "horizon-default"]) == 1
    assert not ready.exists()


class _WeightsLake:
    """A lake that has a model's files once they are `published`."""

    def __init__(self, files: dict[str, bytes]) -> None:
        self.files, self.published = files, False
        self.asked: list[str] = []

    async def download(self, key: str, path: Path) -> str:
        self.asked.append(key)
        if not self.published:
            raise ObjectNotFound(key)
        body = self.files[key.rsplit("/", 1)[1]]
        path.write_bytes(body)
        return hashlib.sha256(body).hexdigest()

    def close(self) -> None: ...


@dataclass
class _Served:
    """What a compute worker did: whether it took work and was ready, before and after the weights were there."""

    lake: _WeightsLake
    waits: int = 0
    took_work: bool = False


def _serve_compute(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, *, on: bool = True, publish: bool = True, stop: bool = False
) -> _Served:
    """Run the compute queue's worker on a lake without the pinned weights, which are published while it waits."""
    import horizon.entrypoints.worker as worker_module
    from horizon.core.model_weights import Weights
    from horizon.core.settings import load_settings
    from horizon.ml.foundation import PRETRAINED

    files = {"config.json": b"{}", "model.safetensors": b"synthetic"}
    digests = {name: hashlib.sha256(body).hexdigest() for name, body in files.items()}
    monkeypatch.setitem(PRETRAINED, "chronos_bolt_small", Weights("chronos_bolt_small", "test", "0" * 40, digests))
    served = _Served(_WeightsLake(files))
    ready = tmp_path / "ready"

    async def connect(_settings: object, **_: object) -> str:
        return "client"

    async def wait(stopping: asyncio.Event, _seconds: float) -> None:
        assert not ready.exists() and not served.took_work
        served.waits += 1
        served.lake.published = publish and served.waits == 2
        if stop:
            stopping.set()

    async def serve_once(_worker: object, _stop: object) -> None:
        served.took_work = True

    monkeypatch.setenv("HORIZON_PRETRAINED_MODELS", str(on).lower())
    monkeypatch.setenv("HORIZON_MODEL_CACHE_DIR", str(tmp_path / "models"))
    monkeypatch.setattr(worker_module, "ready_file", lambda _queue: ready)
    monkeypatch.setattr(worker_module, "connect", connect)
    monkeypatch.setattr(worker_module, "Worker", lambda _client, **_options: None)
    monkeypatch.setattr(worker_module, "serve", serve_once)
    monkeypatch.setattr(worker_module, "_wait_or_stop", wait)
    monkeypatch.setattr(ObjectStorage, "from_settings", lambda _settings: served.lake)
    asyncio.run(worker_module.run_worker(load_settings(), worker_module.FORECAST_COMPUTE_QUEUE))
    return served


def test_the_compute_worker_is_not_ready_without_the_pinned_weights(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """Nor does it take work, which it would fail. It says which model is missing and what publishes it."""
    served = _serve_compute(monkeypatch, tmp_path, publish=False, stop=True)

    assert (served.waits, served.took_work) == (1, False)  # stopped while it waited
    [said] = [record for record in caplog.records if record.message == "not ready: a model's weights are not there"]
    assert vars(said)["model"] == "chronos_bolt_small"
    assert "publish-weights chronos_bolt_small" in vars(said)["publish"]


def test_it_becomes_ready_once_they_are_published(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    served = _serve_compute(monkeypatch, tmp_path)

    assert (served.waits, served.took_work) == (2, True)
    cached = {path.name for path in (tmp_path / "models").rglob("*") if path.is_file()}
    assert cached == {"config.json", "model.safetensors"}  # fetched and checked, so no run waits for them


def test_a_compute_worker_with_pretrained_models_off_asks_for_no_weights(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    served = _serve_compute(monkeypatch, tmp_path, on=False)

    assert (served.waits, served.took_work, served.lake.asked) == (0, True, [])


def test_other_queues_do_not_fetch_weights() -> None:
    from horizon.entrypoints.worker import FORECAST_COMPUTE_QUEUE

    queues = [*REGISTRY, *LAZY_REGISTRY]
    assert [queue for queue in queues if registration_of(queue).prepare] == [FORECAST_COMPUTE_QUEUE]


def test_the_forecast_worker_registers_runs_as_the_setting_says() -> None:
    from horizon.modules.forecasting import api as forecasting

    for on in (True, False):
        resources = Resources(None, object(), pretrained_models=on)  # type: ignore[arg-type]
        register = forecasting.worker_activities(resources)[0]
        assert register.__self__._pretrained is on  # type: ignore[attr-defined]


def test_each_queue_has_a_ready_file_of_its_own() -> None:
    queues = [*REGISTRY, *LAZY_REGISTRY]

    assert len({ready_file(queue) for queue in queues}) == len(queues)
