"""Public interface of the ingestion module: file uploads, saved column mappings and batches (issue #16), and
the data quality report of each batch (issue #17), demand snapshots (issue #149), inventory snapshots
(issue #216), and the rules that compare with what the tenant has plus the data readiness score (issue #211).

This is the only file other modules and entrypoints may import (repository-structure §2). Every service
takes a `TenantContext` from a verified credential (ADR-0016).

The flow:
1. `request_upload` returns a write-once pre-signed URL; the tenant PUTs the file straight to the lake.
2. `complete_upload` starts inspection on the worker (real size, type from the bytes, checksum, header).
3. `find_mapping` returns the mapping saved for the file's columns, if any; `save_mapping` saves one.
4. `start_ingestion` stages the file as one batch of a canonical dataset in `raw/`, once per upload.
5. The same workflow then checks the batch's quality: it ends `validated`, or `quarantined` when a finding
   blocks. `get_report` and `list_series` return the report.
6. A validated demand or inventory batch is merged into a new snapshot of its dataset and ends `committed`.
   `get_snapshot` and `get_inventory_snapshot` return it by id and `read_snapshot` its rows: a run keeps the id
   and reads the same rows later. A validated batch of items, locations, customers, channels or item-locations
   replaces that dataset in the catalog, which keeps the history, and ends `committed`. A hierarchy batch ends
   `validated`.
7. `get_upload` and `get_batch` report progress: statuses, rejection codes, problem counts.
8. `set_severity` says whether codes missing from master data warn or block, and `get_readiness` scores the
   tenant's demand history, per grain.

Bridge Agents (issue #103) use the same flow through the ingestion gateway (`horizon_gateway`), which makes the
tenant context from the agent's certificate: `authenticate_agent` checks the agent's record, `request_agent_upload`
asks for an upload within the tenant's quotas, whole or in parts that can be resumed (`request_part`, `join_parts`,
`abort_parts`, #328), and `heartbeat` records the agent's version. `create_agent` gives a
tenant admin a pending agent and its one-time code, `enrol_agent` spends the code for the agent's first certificate
and `rotate_certificate` signs the next (#34). `register_agent` records one directly,
and `list_agents` and `revoke_agent` show a tenant its agents and end one (#329).

Source mappings (issue #507) say which table of a customer's database feeds which dataset. A tenant admin approves a
version through the routes, and the API signs the agent's job plan (`PlanSigner`). The gateway only hands it out
(`read_agent_plan`), checks that a batch is of a job in it (`start_ingestion` with an `AgentJob`), and keeps how the
last runs went (`report_runs`).

A trial's sample data (issue #49) uses the same flow, with files that a worker writes itself (`place_upload`) and the
scheduler records (`record_placed_upload`).

`router` serves the flow over HTTP (`/v1/uploads`, `/v1/batches`, `/v1/dq-settings`, `/v1/data-readiness`),
for the caller's verified tenant.
"""

from collections.abc import Callable, Sequence
from typing import Any, Protocol

from horizon.core.clickhouse import ClickHouse, TenantIdentities
from horizon.core.platform.object_storage import ObjectStorage
from horizon.core.unit_of_work import UnitOfWork
from horizon.modules.ingestion.application.agents import (
    Issuer,
    agent_actor,
    authenticate_agent,
    create_agent,
    enrol_agent,
    heartbeat,
    list_agents,
    register_agent,
    request_agent_upload,
    revoke_agent,
    rotate_certificate,
)
from horizon.modules.ingestion.application.balances import (
    has_inventory,
    list_inventory_versions,
    load_balances,
    load_newest_balances,
    tell_balances,
)
from horizon.modules.ingestion.application.parts import (
    PartsTicket,
    PartTicket,
    abort_parts,
    join_parts,
    request_part,
)
from horizon.modules.ingestion.application.placed import place_upload, record_placed_upload
from horizon.modules.ingestion.application.plan_signer import PlanSigner, plan_signer_from_settings
from horizon.modules.ingestion.application.quality import get_report, get_severity, list_series, set_severity
from horizon.modules.ingestion.application.readiness import (
    GrainReadiness,
    get_readiness,
    profile_snapshot,
    series_count,
)
from horizon.modules.ingestion.application.serving import LoadedHistory, load_history
from horizon.modules.ingestion.application.snapshots import (
    get_inventory_snapshot,
    get_snapshot,
    latest_demand_snapshot,
    latest_inventory_snapshot,
    list_demand_snapshots,
    read_snapshot,
)
from horizon.modules.ingestion.application.source_mappings import read_agent_plan, report_runs
from horizon.modules.ingestion.application.uploads import (
    AgentJob,
    SavedMapping,
    UploadTicket,
    WorkflowStarter,
    complete_upload,
    find_mapping,
    get_batch,
    get_upload,
    list_uploads,
    request_upload,
    request_upload_in,
    save_mapping,
    start_ingestion,
)
from horizon.modules.ingestion.domain.agent_plans import (
    AgentPlanNotFound,
    AgentPlansUnavailable,
    SignedPlan,
    key_fingerprint,
    signed_bytes,
)
from horizon.modules.ingestion.domain.agents import (
    Agent,
    AgentInfo,
    AgentNotFound,
    AgentQuotas,
    AgentRefused,
    AgentStatus,
    EnrolmentCode,
    InvalidAgent,
    IssuedCertificate,
    NewAgent,
    QuotaExceeded,
)
from horizon.modules.ingestion.domain.errors import (
    AlreadyIngested,
    BatchNotFound,
    IngestionError,
    InvalidHeader,
    InvalidMapping,
    InvalidParts,
    InventorySnapshotNotFound,
    MappingNotFound,
    Problem,
    ReportNotFound,
    SnapshotNotFound,
    SnapshotNotProjected,
    UnsupportedFile,
    UploadExpired,
    UploadNotFound,
    UploadNotReady,
)
from horizon.modules.ingestion.domain.mapping import ColumnMapping, MappingOptions
from horizon.modules.ingestion.domain.quality import Finding, SeriesCounts, Severity, Totals
from horizon.modules.ingestion.domain.readiness import Part, Readiness, ReadinessStats
from horizon.modules.ingestion.domain.snapshots import (
    DemandSnapshot,
    InventorySnapshot,
    Snapshot,
    SnapshotFile,
    SnapshotVersion,
    newest_of_each_grain,
)
from horizon.modules.ingestion.domain.source_mappings import (
    MAX_ACTIVE_PER_AGENT,
    InvalidWindow,
    Job,
    JobNotApproved,
    JobReport,
)
from horizon.modules.ingestion.domain.uploads import (
    MAX_PARTS,
    UPLOAD_URL_TTL,
    Batch,
    BatchStatus,
    FileFormat,
    Rejection,
    Run,
    Upload,
    UploadStatus,
)
from horizon.modules.ingestion.domain.window import Window
from horizon.modules.ingestion.events import BALANCES_LOADED_TOPIC
from horizon.modules.ingestion.http.router import router
from horizon.modules.ingestion.http.source_mappings import router as source_mappings_router
from horizon.modules.ingestion.infrastructure.history_tables import SnapshotReadiness
from horizon.modules.ingestion.infrastructure.quality_tables import StoredReport
from horizon.modules.ingestion.workflows.starter import TemporalStarter
from horizon.modules.ingestion.workflows.uploads import (
    INGEST_TASK_QUEUE,
    MAX_CONCURRENT_FILES,
    HistoryActivities,
    IngestionActivities,
    InspectUploadWorkflow,
    StageBatchWorkflow,
)

WORKFLOWS: Sequence[type] = (InspectUploadWorkflow, StageBatchWorkflow)


class WorkerResources(Protocol):
    """What the worker gives activities (horizon.entrypoints.worker.Resources)."""

    @property
    def unit_of_work(self) -> UnitOfWork: ...

    @property
    def storage(self) -> ObjectStorage: ...

    @property
    def clickhouse(self) -> ClickHouse | None: ...

    @property
    def identities(self) -> TenantIdentities | None: ...


def worker_activities(resources: WorkerResources) -> Sequence[Callable[..., Any]]:
    """The activities of `INGEST_TASK_QUEUE`, bound to the worker's database and lake clients."""
    serves = resources.clickhouse is not None and resources.identities is not None
    activities = IngestionActivities(resources.unit_of_work, resources.storage, serves=serves)
    return (
        activities.inspect,
        activities.stage,
        activities.validate,
        activities.commit,
        activities.profile,
        activities.retain,
        activities.has_history,
    )


def projection_activities(resources: WorkerResources) -> Sequence[Callable[..., Any]]:
    """The load of a committed demand or inventory snapshot, on the queue whose workers hold ClickHouse
    (`PROJECTION_TASK_QUEUE` of `horizon.core.workflows.projection_queue`). Refuses a worker without ClickHouse:
    its loads could never run."""
    if resources.clickhouse is None or resources.identities is None:
        raise RuntimeError("the projection queue needs ClickHouse: set HORIZON_CH_URL and HORIZON_CH_KEY")
    made = HistoryActivities(resources.unit_of_work, resources.storage, resources.clickhouse, resources.identities)
    return (made.load,)


__all__ = [
    "BALANCES_LOADED_TOPIC",
    "MAX_ACTIVE_PER_AGENT",
    "AgentJob",
    "AgentPlanNotFound",
    "AgentPlansUnavailable",
    "InvalidWindow",
    "Job",
    "JobNotApproved",
    "JobReport",
    "PlanSigner",
    "SignedPlan",
    "key_fingerprint",
    "plan_signer_from_settings",
    "read_agent_plan",
    "report_runs",
    "signed_bytes",
    "Agent",
    "AgentInfo",
    "AgentNotFound",
    "AgentQuotas",
    "AgentRefused",
    "AgentStatus",
    "EnrolmentCode",
    "InvalidAgent",
    "IssuedCertificate",
    "Issuer",
    "NewAgent",
    "QuotaExceeded",
    "agent_actor",
    "authenticate_agent",
    "create_agent",
    "enrol_agent",
    "heartbeat",
    "list_agents",
    "register_agent",
    "request_agent_upload",
    "revoke_agent",
    "rotate_certificate",
    "INGEST_TASK_QUEUE",
    "MAX_CONCURRENT_FILES",
    "MAX_PARTS",
    "InvalidParts",
    "PartTicket",
    "PartsTicket",
    "UploadExpired",
    "abort_parts",
    "join_parts",
    "request_part",
    "UPLOAD_URL_TTL",
    "WORKFLOWS",
    "AlreadyIngested",
    "Batch",
    "BatchNotFound",
    "BatchStatus",
    "ColumnMapping",
    "DemandSnapshot",
    "FileFormat",
    "Finding",
    "GrainReadiness",
    "IngestionError",
    "InvalidHeader",
    "InvalidMapping",
    "InventorySnapshot",
    "LoadedHistory",
    "MappingNotFound",
    "MappingOptions",
    "Part",
    "Problem",
    "Readiness",
    "ReadinessStats",
    "Rejection",
    "ReportNotFound",
    "Run",
    "SavedMapping",
    "SeriesCounts",
    "Severity",
    "Snapshot",
    "SnapshotFile",
    "InventorySnapshotNotFound",
    "SnapshotNotFound",
    "SnapshotNotProjected",
    "SnapshotReadiness",
    "SnapshotVersion",
    "StoredReport",
    "TemporalStarter",
    "Totals",
    "UnsupportedFile",
    "Upload",
    "UploadNotFound",
    "UploadNotReady",
    "UploadStatus",
    "list_uploads",
    "place_upload",
    "record_placed_upload",
    "UploadTicket",
    "Window",
    "WorkerResources",
    "WorkflowStarter",
    "complete_upload",
    "find_mapping",
    "get_batch",
    "get_readiness",
    "profile_snapshot",
    "series_count",
    "get_severity",
    "get_inventory_snapshot",
    "get_report",
    "get_snapshot",
    "latest_demand_snapshot",
    "latest_inventory_snapshot",
    "get_upload",
    "list_demand_snapshots",
    "has_inventory",
    "list_inventory_versions",
    "list_series",
    "load_balances",
    "load_history",
    "load_newest_balances",
    "newest_of_each_grain",
    "tell_balances",
    "projection_activities",
    "read_snapshot",
    "request_upload",
    "request_upload_in",
    "router",
    "save_mapping",
    "set_severity",
    "source_mappings_router",
    "start_ingestion",
    "worker_activities",
]
