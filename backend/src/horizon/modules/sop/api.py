"""Public interface of the sop module: S&OP cycles with their stages, tasks and deadlines (issue #45,
05-planning-engine §7).

- `router` has the cycles. `in_running_cycle` is what the planning module asks before it publishes or reopens a plan.
- The scheduler starts `remind` for each `SOP_DEADLINE_KIND` row of `core.due_work`. It writes a `SOP_DEADLINE_TOPIC`
  event, and `told_of` says whom that tells, for the notifications.

This is the only file other modules may import (repository-structure §2, enforced by import-linter).
Every public function takes a `TenantContext`, or a connection in a tenant transaction.
"""

from horizon.modules.sop.application.cycles import in_running_cycle
from horizon.modules.sop.application.reminders import (
    SOP_DEADLINE_KIND,
    SOP_DEADLINE_TOPIC,
    DeadlineTold,
    remind,
    told_of,
)
from horizon.modules.sop.domain.errors import SopError
from horizon.modules.sop.http.router import router

__all__: list[str] = [
    "SOP_DEADLINE_KIND",
    "SOP_DEADLINE_TOPIC",
    "DeadlineTold",
    "SopError",
    "in_running_cycle",
    "remind",
    "router",
    "told_of",
]
