"""tenancy, support: a tenant's data is shown to support only while the tenant allows it (issue #551, ADR-0034).

- `tenancy.support_accesses` has a row for each access: who of the Horizon team asked, why and for how many hours, what
  a tenant admin answered, and how it ended. The console's role asks and may end; only the API's role may answer. A
  trigger allows each step once and writes every time with the database's clock, so no statement names a date.
- A second trigger tells the tenant's admins (outbox) and makes the scheduler write the end into the tenant's log
  (`core.due_work`). It writes only these two kinds of row, so the console's role needs no grant on either table.
- A notice can be of support access (`support_requested`, `support_opened`).
- The schema `support` has a view for each thing that support may look at, with named columns. `console_rt` reads the
  views and no table behind them. A view answers only while `support.reading` holds: the transaction names a committed
  `support_access.read` event of the tenant's log for this view, seconds old, whose actor asked for an access that a
  tenant admin approved and that has not ended.

Revision ID: 3f7a9c1e5d24
Revises: 5b8d1f6a3c97
Create Date: 2026-12-29 19:00:00
"""

from collections.abc import Sequence

from alembic import op

from horizon.core.tenant_tables import tenant_isolation_statements

revision: str = "3f7a9c1e5d24"
down_revision: str | Sequence[str] | None = "5b8d1f6a3c97"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

TENANT = "NULLIF(current_setting('app.tenant_id', true), '')::uuid"
SAFE = "SET search_path = pg_catalog, pg_temp SET timezone = 'UTC'"
REFUSED = "USING ERRCODE = 'check_violation'"

# Every kind of notice there is, as 5c1d8f3a9e60 left them, and the two of support access. Those two are of no run, plan
# or comment, and have no preference: nobody can switch them off.
KINDS = """
    (kind IN ('run_completed', 'run_failed') AND run_id IS NOT NULL AND num_nonnulls(plan_version_id, comment_id) = 0)
    OR (kind IN ('comment_mention', 'comment_reply') AND run_id IS NULL
        AND num_nonnulls(plan_version_id, comment_id) = 2)
    OR (kind IN ({alone}) AND num_nonnulls(run_id, plan_version_id, comment_id) = 0)
"""
SUPPORT_KINDS = "'support_requested', 'support_opened'"

TABLE = """
CREATE TABLE tenancy.support_accesses (
    tenant_id uuid NOT NULL REFERENCES tenancy.tenants (id),
    id uuid NOT NULL,
    requested_by text NOT NULL CHECK (length(requested_by) BETWEEN 1 AND 255),
    reason text NOT NULL CHECK (char_length(btrim(reason)) >= 10 AND char_length(reason) <= 500),
    hours smallint NOT NULL CHECK (hours BETWEEN 1 AND 4),
    requested_at timestamptz NOT NULL,
    answer_by timestamptz NOT NULL,
    answer text CHECK (answer IN ('approved', 'declined')),
    answered_by text CHECK (answered_by <> ''),
    answered_at timestamptz,
    ends_at timestamptz,
    ended_by_user text CHECK (ended_by_user <> ''),
    ended_by_platform text CHECK (ended_by_platform <> ''),
    lapsed boolean NOT NULL DEFAULT false,
    ended_at timestamptz,
    reads integer NOT NULL DEFAULT 0 CONSTRAINT support_accesses_reads CHECK (reads BETWEEN 0 AND 1000),
    PRIMARY KEY (tenant_id, id),
    CONSTRAINT support_accesses_answer CHECK (num_nonnulls(answer, answered_by, answered_at) IN (0, 3)),
    CONSTRAINT support_accesses_opened CHECK ((ends_at IS NOT NULL) = (answer IS NOT NULL AND answer = 'approved')),
    CONSTRAINT support_accesses_four_hours CHECK (ends_at <= answered_at + interval '4 hours'),
    CONSTRAINT support_accesses_one_end CHECK (num_nonnulls(ended_by_user, ended_by_platform) + lapsed::int <= 1),
    CONSTRAINT support_accesses_read_when_open CHECK (reads = 0 OR ends_at IS NOT NULL)
)
"""

# Runs as the role that writes, whose column privileges say which of these steps it can ask for at all. One statement
# makes one step. Whatever else it names is put back: no role writes a time.
STEPS = f"""
CREATE FUNCTION tenancy.support_access_steps() RETURNS trigger LANGUAGE plpgsql {SAFE} AS $$
DECLARE
    clock timestamptz := clock_timestamp();
    answers boolean;
    user_ends boolean;
    platform_ends boolean;
    lapses boolean;
    counts boolean;
BEGIN
    IF TG_OP = 'INSERT' THEN
        NEW.requested_at := clock;
        NEW.answer_by := clock + interval '72 hours';
        NEW.answer := NULL;
        NEW.answered_by := NULL;
        NEW.answered_at := NULL;
        NEW.ends_at := NULL;
        NEW.ended_by_user := NULL;
        NEW.ended_by_platform := NULL;
        NEW.lapsed := false;
        NEW.ended_at := NULL;
        NEW.reads := 0;
        RETURN NEW;
    END IF;
    IF (NEW.tenant_id, NEW.id, NEW.requested_by, NEW.reason, NEW.hours)
       IS DISTINCT FROM (OLD.tenant_id, OLD.id, OLD.requested_by, OLD.reason, OLD.hours) THEN
        RAISE EXCEPTION 'what was asked for does not change' {REFUSED};
    END IF;
    IF OLD.ended_at IS NOT NULL THEN
        RAISE EXCEPTION 'the support access has ended' {REFUSED};
    END IF;
    NEW.requested_at := OLD.requested_at;
    NEW.answer_by := OLD.answer_by;
    NEW.answered_at := OLD.answered_at;
    NEW.ends_at := OLD.ends_at;
    NEW.ended_at := NULL;
    answers := (NEW.answer, NEW.answered_by) IS DISTINCT FROM (OLD.answer, OLD.answered_by);
    user_ends := NEW.ended_by_user IS DISTINCT FROM OLD.ended_by_user;
    platform_ends := NEW.ended_by_platform IS DISTINCT FROM OLD.ended_by_platform;
    lapses := NEW.lapsed IS DISTINCT FROM OLD.lapsed;
    counts := NEW.reads IS DISTINCT FROM OLD.reads;
    IF answers::int + user_ends::int + platform_ends::int + lapses::int + counts::int <> 1 THEN
        RAISE EXCEPTION 'one step of a support access at a time' {REFUSED};
    END IF;
    IF answers THEN
        IF OLD.answer IS NOT NULL OR NEW.answer IS NULL OR clock >= OLD.answer_by THEN
            RAISE EXCEPTION 'the request does not wait for an answer' {REFUSED};
        END IF;
        NEW.answered_at := clock;
        IF NEW.answer = 'approved' THEN
            NEW.ends_at := clock + make_interval(hours => NEW.hours);
        ELSE
            NEW.ended_at := clock;
        END IF;
    ELSIF lapses THEN
        -- Its time is over: the end is when that was, however late somebody writes it down.
        IF NOT NEW.lapsed OR clock < coalesce(OLD.ends_at, OLD.answer_by) THEN
            RAISE EXCEPTION 'the time of the support access is not over' {REFUSED};
        END IF;
        NEW.ended_at := coalesce(OLD.ends_at, OLD.answer_by);
    ELSE
        IF clock >= coalesce(OLD.ends_at, OLD.answer_by) THEN
            RAISE EXCEPTION 'the time of the support access is over' {REFUSED};
        END IF;
        IF OLD.ends_at IS NULL AND NOT platform_ends THEN
            RAISE EXCEPTION 'the support access is not open' {REFUSED};
        END IF;
        IF counts THEN
            IF NEW.reads <> OLD.reads + 1 THEN
                RAISE EXCEPTION 'reads are counted one by one' {REFUSED};
            END IF;
        ELSE
            NEW.ended_at := clock;
        END IF;
    END IF;
    RETURN NEW;
END
$$
"""

# Runs as the owner, bound to the row's tenant, which row-level security has accepted by then.
FOLLOWS = f"""
CREATE FUNCTION tenancy.support_access_follows() RETURNS trigger LANGUAGE plpgsql SECURITY DEFINER {SAFE} AS $$
BEGIN
    IF TG_OP = 'INSERT' OR (NEW.answer = 'approved' AND OLD.answer IS NULL) THEN
        INSERT INTO core.outbox (tenant_id, event_id, topic, payload) VALUES (
            NEW.tenant_id, gen_random_uuid(),
            CASE TG_OP WHEN 'INSERT' THEN 'tenancy.support_requested' ELSE 'tenancy.support_opened' END,
            jsonb_build_object('access_id', NEW.id)
        );
        INSERT INTO core.due_work (tenant_id, kind, item_id, due_at)
        VALUES (NEW.tenant_id, 'support-access', NEW.id::text, coalesce(NEW.ends_at, NEW.answer_by))
        ON CONFLICT (tenant_id, kind, item_id) DO UPDATE SET due_at = EXCLUDED.due_at, leased_until = NULL;
    ELSIF NEW.ended_at IS NOT NULL THEN
        DELETE FROM core.due_work
        WHERE tenant_id = NEW.tenant_id AND kind = 'support-access' AND item_id = NEW.id::text;
    END IF;
    RETURN NULL;
END
$$
"""  # noqa: S608 - module constants only

# The door of every view: the tenant whose rows the caller may read now. NULL, never an error, for a caller who may not
# read: the view is then empty.
#
# - It answers with the tenant, and each view compares its rows with the answer. Row-level security alone is not enough:
#   it reads `app.tenant_id` again at each scan, and a statement can change that setting half-way, after the door said
#   yes for another tenant.
# - The transaction has written nothing (it has no id of its own), so the event it sees was committed by an earlier one:
#   a read that is rolled back leaves its record all the same.
# - `read committed`: any other level would go on seeing an access that the tenant has ended meanwhile.
# - The clock is read once, into a variable: a volatile call in the query would keep it from the index and the month.
# - `occurred_at` can be written by whoever inserts events, so one from the future counts for no longer than a true one.
#   The 5 seconds are for a clock that is set back between the two transactions.
READING = f"""
CREATE FUNCTION support.reading(what text) RETURNS uuid LANGUAGE plpgsql STABLE SECURITY DEFINER {SAFE} AS $$
DECLARE
    tenant uuid := {TENANT};
    record_id uuid := NULLIF(current_setting('app.support_read', true), '')::uuid;
    clock timestamptz := clock_timestamp();
    earliest timestamptz := clock - interval '30 seconds';
    latest timestamptz := clock + interval '5 seconds';
    reader text;
    access text;
BEGIN
    IF tenant IS NULL OR record_id IS NULL OR what IS NULL
       OR pg_current_xact_id_if_assigned() IS NOT NULL
       OR current_setting('transaction_isolation') <> 'read committed' THEN
        RETURN NULL;
    END IF;
    -- RLS binds the owner only while it is neither a superuser nor BYPASSRLS: show nothing otherwise.
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = current_user AND (rolsuper OR rolbypassrls)) THEN
        RETURN NULL;
    END IF;
    SELECT e.actor_id, e.target_id INTO reader, access FROM audit.events e
    WHERE e.tenant_id = tenant AND e.occurred_at > earliest AND e.occurred_at < latest AND e.id = record_id
      AND e.action = 'support_access.read' AND e.actor_type = 'platform_admin'
      AND e.target_type = 'support_access' AND e.details ->> 'view' = what;
    IF NOT FOUND THEN
        RETURN NULL;
    END IF;
    RETURN (
        SELECT a.tenant_id FROM tenancy.support_accesses a JOIN tenancy.tenants t ON t.id = a.tenant_id
        WHERE a.tenant_id = tenant AND a.id::text = access AND a.requested_by = reader
          AND a.answer = 'approved' AND a.ended_at IS NULL AND a.ends_at > clock AND t.status = 'active'
    );
END
$$
"""  # noqa: S608 - module constants only

# What support may look at. Every column is chosen: no id of a user, no key or place of a file, no hash. The condition
# is a query of its own, so the database asks it once a statement. Its answer is the tenant whose rows are shown.
#
# The lists are ordered inside, as they are read: a view that is a barrier is planned by itself, and without its order
# each page would read and sort every row of the tenant. For the same reason the batch of an upload, at most one, is
# looked up for each upload shown (`LATERAL … LIMIT 1`), and not joined for all of them.
#
# A run that still runs after 12 hours and 40 minutes was lost (`RUN_LIFETIME`; a test compares the two).
VIEWS = {
    "forecast_runs": """
        SELECT r.id, r.scope,
               CASE WHEN lost.yes THEN 'failed' ELSE r.status END AS status,
               CASE WHEN lost.yes THEN 'run_lost' ELSE r.error_code END AS error_code,
               r.as_of, r.horizon, r.snapshot_id, r.inventory_snapshot_id, r.configuration, r.code_version,
               r.created_at, r.finished_at, r.published_at
        FROM forecasting.runs r
        CROSS JOIN LATERAL (
            SELECT r.status = 'running' AND r.created_at < now() - interval '12 hours 40 minutes' AS yes
        ) lost
    """,
    "data_loads": """
        SELECT u.id, u.filename, u.file_format, u.size, u.status, u.rejection, u.created_at,
               b.id AS batch_id, b.dataset, b.status AS batch_status, b.rows, b.problems,
               b.window_first, b.window_last, b.created_at AS batch_created_at, b.finished_at AS batch_finished_at
        FROM ingestion.uploads u
        LEFT JOIN LATERAL (
            SELECT * FROM ingestion.batches one WHERE one.tenant_id = u.tenant_id AND one.upload_id = u.id LIMIT 1
        ) b ON true
    """,
    "data_quality": """
        SELECT q.batch_id, q.grain, q.rows, q.findings, q.totals, q.created_at FROM ingestion.dq_reports q
    """,
}


ROWS = {"forecast_runs": "r", "data_loads": "u", "data_quality": "q"}  # the table whose rows each view shows
ORDERS = {
    "forecast_runs": "ORDER BY r.created_at DESC, r.id DESC",  # the index runs_by_creation
    "data_loads": "ORDER BY u.id DESC",  # the primary key; an upload's id is made of its time
}


def _notice_kinds(alone: str) -> None:
    op.execute(
        "ALTER TABLE notifications.notices DROP CONSTRAINT notices_kind_check, "
        f"ADD CONSTRAINT notices_kind_check CHECK ({KINDS.format(alone=alone)})"
    )


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.execute(TABLE)
    # The lists of both sides, the newest first.
    op.execute("CREATE INDEX support_accesses_newest ON tenancy.support_accesses (tenant_id, requested_at, id)")
    for statement in tenant_isolation_statements("support_accesses", schema="tenancy"):
        op.execute(statement)
    op.execute(STEPS)
    op.execute(FOLLOWS)
    op.execute("REVOKE ALL ON FUNCTION tenancy.support_access_steps(), tenancy.support_access_follows() FROM PUBLIC")
    op.execute(
        "CREATE TRIGGER support_access_steps BEFORE INSERT OR UPDATE ON tenancy.support_accesses "
        "FOR EACH ROW EXECUTE FUNCTION tenancy.support_access_steps()"
    )
    op.execute(
        "CREATE TRIGGER support_access_follows AFTER INSERT OR UPDATE ON tenancy.support_accesses "
        "FOR EACH ROW EXECUTE FUNCTION tenancy.support_access_follows()"
    )
    # The answer is the API's alone; asking and counting are the console's alone. The console sees no user's id.
    op.execute("GRANT SELECT ON tenancy.support_accesses TO api_rt")
    op.execute("GRANT UPDATE (answer, answered_by, ended_by_user, lapsed) ON tenancy.support_accesses TO api_rt")
    op.execute(
        "GRANT SELECT (tenant_id, id, requested_by, reason, hours, requested_at, answer_by, answer, answered_at, "
        "ends_at, ended_by_platform, lapsed, ended_at, reads), "
        "INSERT (tenant_id, id, requested_by, reason, hours), UPDATE (ended_by_platform, reads) "
        "ON tenancy.support_accesses TO console_rt"
    )
    # An export of a user's data says which accesses they answered or ended, and not what was asked (ADR-0027).
    op.execute(
        "GRANT SELECT (tenant_id, id, answered_by, answered_at, ended_by_user, ended_at) "
        "ON tenancy.support_accesses TO subject_rt"
    )
    _notice_kinds(f"'sso_ending', {SUPPORT_KINDS}")
    op.execute("CREATE SCHEMA support")
    op.execute(READING)
    op.execute("REVOKE ALL ON FUNCTION support.reading(text) FROM PUBLIC")
    op.execute("GRANT USAGE ON SCHEMA support TO console_rt")
    op.execute("GRANT EXECUTE ON FUNCTION support.reading(text) TO console_rt")
    for name, query in VIEWS.items():
        op.execute(
            f"CREATE VIEW support.{name} WITH (security_barrier) AS {query} "
            f"WHERE {ROWS[name]}.tenant_id = (SELECT support.reading('{name}')) {ORDERS.get(name, '')}"
        )
        op.execute(f"GRANT SELECT ON support.{name} TO console_rt")


def downgrade() -> None:
    for name in VIEWS:
        op.execute(f"DROP VIEW support.{name}")
    op.execute("DROP FUNCTION support.reading(text)")
    op.execute("DROP SCHEMA support")
    op.execute("DROP TABLE tenancy.support_accesses")
    op.execute("DROP FUNCTION tenancy.support_access_steps()")
    op.execute("DROP FUNCTION tenancy.support_access_follows()")
    op.execute("DELETE FROM core.due_work WHERE kind = 'support-access'")
    op.execute("ALTER TABLE notifications.notices NO FORCE ROW LEVEL SECURITY")
    op.execute(f"DELETE FROM notifications.notices WHERE kind IN ({SUPPORT_KINDS})")  # noqa: S608 - a constant
    op.execute("ALTER TABLE notifications.notices FORCE ROW LEVEL SECURITY")
    _notice_kinds("'sso_ending'")
