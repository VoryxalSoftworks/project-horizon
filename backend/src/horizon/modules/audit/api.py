"""Public interface of the audit module: record who changed what, and read it back (08 §10; issue #10).

This is the only file other modules may import (repository-structure §2, enforced by import-linter).

A service that changes state takes an `Actor` and calls `record` inside the transaction of the change. A route
gets its actor from `Caller`, a workflow activity from `Actor.system(workflow_id)`. The function that starts
the change is marked `horizon.core.auditing.audited`. The runtimes cannot alter or remove an event.
"""

from horizon.modules.audit.application.log import list_events, record
from horizon.modules.audit.domain.errors import AuditError
from horizon.modules.audit.domain.event import Actor, ActorType, Event
from horizon.modules.audit.http.router import Caller, router
from horizon.modules.audit.infrastructure.events_table import EventFilter

__all__: list[str] = [
    "Actor",
    "ActorType",
    "AuditError",
    "Caller",
    "Event",
    "EventFilter",
    "list_events",
    "record",
    "router",
]
