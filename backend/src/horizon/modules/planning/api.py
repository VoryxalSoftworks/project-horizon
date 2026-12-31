"""Public interface of the planning module: plan versions and their lifecycle (05-planning-engine §2, issue #29), and
the grid of one (issues #414 and #418), its edits (issue #431) and its locks (issue #506). `GRID_WORKFLOWS` and
`GridActivities` run on the projection queue. `exported_plan` and `read_plan_rows` are what the export of one takes from
here (issue #314), and `published_plan` and `read_plan_demand` what a purchase calculation takes (issue #46);
`plan_to_buy_from` names the plan of one that starts by itself (issue #553).

`PlanRetentionWorkflow` deletes frozen plans past their period every week (issue #463); `preview_plans` says
which. `PlanFreezeWorkflow` freezes a published plan as its first period begins, and
`PlanAccuracyWorkflow` compares the frozen ones with what was sold every day (issue #32).

`last_published_plan` and `read_plan_items` are what a copy for a supplier takes (issue #145).

`plan_metrics` is what a metric query reads a plan's numbers with (issue #563): it answers a `Question`.

`told_of` says whom a comment tells, for the notifications (issue #108), whose event is `ADDED_TOPIC`.
`PlanTopic` is what people who have a version open see live (issue #109).

`lock_plan` and `make_move` move a plan in the transaction of an S&OP cycle (issue #45), and `tell_plan` shows it to who
has the plan open. Every caller of the first two asks the cycle's gates before. `remind_of_review` tells the owners of a
demand review of its deadline: the scheduler starts it for each `REVIEW_KIND` row, and `review_told` says whom its
event, `REVIEW_DEADLINE_TOPIC`, tells.

This is the only file other modules may import (repository-structure §2, enforced by import-linter).
Every public function takes a `TenantContext`.
"""

from collections.abc import Sequence

from horizon.modules.planning.application.comments import ADDED_TOPIC, told_of
from horizon.modules.planning.application.export_rows import read_plan_rows
from horizon.modules.planning.application.plan_demand import PlanItems, plan_to_buy_from, read_plan_demand
from horizon.modules.planning.application.plan_items import ItemDemand, ItemsOfPlan, LastPublished, read_plan_items
from horizon.modules.planning.application.plan_metrics import PlanAnswer
from horizon.modules.planning.application.plan_retention import enroll_plan_retention, preview_plans
from horizon.modules.planning.application.review_reminders import (
    REVIEW_DEADLINE_TOPIC,
    ReviewTold,
    remind_of_review,
    review_told,
)
from horizon.modules.planning.application.versions import PUBLISHED_TOPIC, lock_plan, make_move
from horizon.modules.planning.domain.errors import (
    AdjustmentsPending,
    GridLoadFailed,
    GridNotReady,
    InvalidGridQuery,
    PlanningError,
    PlanVersionNotFound,
    PlanVersionWrongState,
)
from horizon.modules.planning.domain.fva import ACCURACY_KIND, FREEZE_KIND
from horizon.modules.planning.domain.grid import Bucket, Filter, Hierarchy, Level
from horizon.modules.planning.domain.plan_metrics import AnswerRow, Key, Measure, Question
from horizon.modules.planning.domain.plan_retention import PLAN_RETENTION_KIND
from horizon.modules.planning.domain.versions import Move, PlanStatus, PlanVersion
from horizon.modules.planning.http.comments import router as comments_router
from horizon.modules.planning.http.demand_review import router as demand_review_router
from horizon.modules.planning.http.edits import router as edits_router
from horizon.modules.planning.http.exports import exported_plan, last_published_plan, published_plan
from horizon.modules.planning.http.fva import router as fva_router
from horizon.modules.planning.http.grid import ranges_router
from horizon.modules.planning.http.grid import router as grid_router
from horizon.modules.planning.http.live import PlanTopic, tell_plan
from horizon.modules.planning.http.locks import router as locks_router
from horizon.modules.planning.http.metrics import PlanMetrics, plan_metrics
from horizon.modules.planning.http.router import creation_router, router
from horizon.modules.planning.infrastructure.review_due import REVIEW_KIND
from horizon.modules.planning.workflows.accuracy import PlanAccuracyWorkflow
from horizon.modules.planning.workflows.edits import PlanEditsWorkflow
from horizon.modules.planning.workflows.freeze import PlanFreezeWorkflow
from horizon.modules.planning.workflows.fva_starter import start_due_accuracy, start_due_freeze
from horizon.modules.planning.workflows.grid_activities import GridActivities
from horizon.modules.planning.workflows.grid_load import PlanGridLoadWorkflow
from horizon.modules.planning.workflows.plan_retention import PlanRetentionWorkflow
from horizon.modules.planning.workflows.plan_retention_starter import start_due_plan_retention

GRID_WORKFLOWS: Sequence[type] = (
    PlanGridLoadWorkflow,
    PlanEditsWorkflow,
    PlanRetentionWorkflow,
    PlanFreezeWorkflow,
    PlanAccuracyWorkflow,
)

__all__: list[str] = [
    "ACCURACY_KIND",
    "ADDED_TOPIC",
    "FREEZE_KIND",
    "GRID_WORKFLOWS",
    "PLAN_RETENTION_KIND",
    "PUBLISHED_TOPIC",
    "REVIEW_DEADLINE_TOPIC",
    "REVIEW_KIND",
    "AdjustmentsPending",
    "AnswerRow",
    "Bucket",
    "Filter",
    "GridActivities",
    "Move",
    "GridLoadFailed",
    "GridNotReady",
    "Hierarchy",
    "InvalidGridQuery",
    "ItemDemand",
    "ItemsOfPlan",
    "Key",
    "LastPublished",
    "Level",
    "Measure",
    "PlanAnswer",
    "PlanItems",
    "PlanMetrics",
    "PlanStatus",
    "PlanTopic",
    "PlanVersion",
    "PlanVersionNotFound",
    "PlanVersionWrongState",
    "PlanningError",
    "ReviewTold",
    "Question",
    "comments_router",
    "creation_router",
    "demand_review_router",
    "edits_router",
    "enroll_plan_retention",
    "exported_plan",
    "fva_router",
    "grid_router",
    "last_published_plan",
    "lock_plan",
    "locks_router",
    "make_move",
    "plan_metrics",
    "plan_to_buy_from",
    "preview_plans",
    "ranges_router",
    "published_plan",
    "read_plan_demand",
    "read_plan_items",
    "read_plan_rows",
    "remind_of_review",
    "review_told",
    "router",
    "start_due_accuracy",
    "start_due_freeze",
    "start_due_plan_retention",
    "tell_plan",
    "told_of",
]
