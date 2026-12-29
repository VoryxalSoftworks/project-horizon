"""inventory: simulations of inventory policies (issue #128).

`inventory.policy_simulations`: one simulation of policies over the demand of a forecast run, with its result. One runs
at a time per tenant (a partial unique index). The API adds it, and the worker ends it.

It only adds, and the code before this revision does not use it.

Revision ID: c3f81d6a9e27
Revises: 3f7a9c1e5d24
Create Date: 2026-12-29 15:00:00
"""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op

from horizon.core.tenant_tables import tenant_isolation_statements

revision: str = "c3f81d6a9e27"
down_revision: str | Sequence[str] | None = "3f7a9c1e5d24"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

SIMULATIONS = """
CREATE TABLE inventory.policy_simulations (
    tenant_id uuid NOT NULL,
    id uuid NOT NULL,
    run_id uuid NOT NULL,               -- no reference: a simulation stays when retention deletes its run
    scope jsonb NOT NULL,
    changes jsonb NOT NULL,             -- the policies compared with the run's, by what each changes
    status text NOT NULL DEFAULT 'running' CHECK (status IN ('running', 'completed', 'failed')),
    error_code text,
    created_at timestamptz NOT NULL DEFAULT now(),
    created_by text NOT NULL,
    attempt uuid,                       -- the worker's attempt that may write: a new one takes over from a lost one
    finished_at timestamptz,
    method text,                        -- the version of the replay
    skipped jsonb,
    groups jsonb,                       -- the policies side by side, in all and by segment
    PRIMARY KEY (tenant_id, id),
    CHECK ((status = 'running') = (finished_at IS NULL)),
    CHECK ((status = 'failed') = (error_code IS NOT NULL)),
    CHECK ((status = 'completed') = (num_nulls(method, skipped, groups) = 0))
)
"""


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.execute(SIMULATIONS)
    op.execute(
        "CREATE UNIQUE INDEX one_simulation_at_a_time ON inventory.policy_simulations (tenant_id) "
        "WHERE status = 'running'"
    )
    for statement in tenant_isolation_statements("policy_simulations", schema="inventory"):
        op.execute(statement)
    op.execute("GRANT SELECT ON inventory.policy_simulations TO api_rt, worker_rt")
    op.execute(
        "GRANT INSERT (tenant_id, id, run_id, scope, changes, created_by) ON inventory.policy_simulations TO api_rt"
    )
    op.execute(
        "GRANT UPDATE (status, error_code, attempt, finished_at, method, skipped, groups) "
        "ON inventory.policy_simulations TO worker_rt"
    )
    op.execute("GRANT SELECT (tenant_id, id, created_by, created_at) ON inventory.policy_simulations TO subject_rt")


def downgrade() -> None:
    """The simulations go."""
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.execute("DROP TABLE inventory.policy_simulations")
