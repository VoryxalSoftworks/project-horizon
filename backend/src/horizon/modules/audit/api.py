"""Public interface of the audit module: record who changed what, and read it back (08 §10; issue #10).

This is the only file other modules may import (repository-structure §2, enforced by import-linter).

A service that changes state takes an `Actor` and calls `record` inside the transaction of the change. A route
gets its actor from `Caller`, a workflow activity from `Actor.system(workflow_id)`. The function that starts
the change is marked `horizon.core.auditing.audited`. The runtimes cannot alter or remove an event.

The audit worker (`audit_rt`) seals each closed day into a locked digest (`seal_pending`) and checks a period
against the digests (`check_period`), one tenant at a time (issue #213). It does both every day, by
`DailyAuditWorkflow` on its own task queue, for each tenant `enroll` made due. The same workflow drops the log's
oldest month once it ended 5 years ago (issue #464).
"""

from horizon.modules.audit.application.enrolment import enroll
from horizon.modules.audit.application.integrity import CheckResult, SealResult, check_period, seal_pending
from horizon.modules.audit.application.log import list_events, record
from horizon.modules.audit.domain.errors import AuditError
from horizon.modules.audit.domain.event import Actor, ActorType, Event
from horizon.modules.audit.domain.integrity import Finding, FindingKind
from horizon.modules.audit.domain.schedule import AUDIT_KIND
from horizon.modules.audit.http.router import Caller, router
from horizon.modules.audit.infrastructure.digests import DigestStore
from horizon.modules.audit.infrastructure.events_table import EventFilter
from horizon.modules.audit.workflows.activities import worker_activities
from horizon.modules.audit.workflows.daily_audit import AUDIT_TASK_QUEUE, DailyAuditWorkflow
from horizon.modules.audit.workflows.starter import start_due_audit

WORKFLOWS: list[type] = [DailyAuditWorkflow]

__all__: list[str] = [
    "AUDIT_KIND",
    "AUDIT_TASK_QUEUE",
    "Actor",
    "ActorType",
    "AuditError",
    "Caller",
    "CheckResult",
    "DigestStore",
    "Event",
    "EventFilter",
    "Finding",
    "FindingKind",
    "SealResult",
    "WORKFLOWS",
    "check_period",
    "enroll",
    "list_events",
    "record",
    "router",
    "seal_pending",
    "start_due_audit",
    "worker_activities",
]
