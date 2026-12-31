"""tenancy, support: support reads the numbers of forecasts and plans, which are in ClickHouse, with keys that this
database gives out (issue #596, ADR-0034).

- `tenancy.support_seeds`: a random seed for each open access that was approved for version 3 of the list. No role
  reads it. A trigger makes it at the approval, with a row of `core.due_work`, and deletes both when the access ends.
- A key is made of the seed, of what is looked at and of a slot of 5 seconds. `support.number_key` gives the console
  the key of the slot that runs, and only while `support.reading` answers, so for a committed record of an open access.
- ClickHouse has the hashes of the keys and nothing else. `support.key_hashes` gives them to the worker that copies
  them: a key cannot be made from its hash, and the function gives no key.
- `tenancy.support_logins`: the two users that sign in to ClickHouse for this, which the migration job makes. No role
  reads it. The login that reads comes with a key, and reads no row without one. The one that writes is the worker's.
- Version 3 of the list adds `run_numbers` and `plan_numbers`. The views of that name say what is loaded, without a
  number of a series. `support.reading` is that of d7a4c2e81b56 with the two names.

Revision ID: 4b9e2d7f6a35
Revises: 7b2e9f4c6a18
Create Date: 2026-12-31 20:00:00
"""

from collections.abc import Sequence

from alembic import op

from horizon.core.tenant_tables import tenant_isolation_statements

revision: str = "4b9e2d7f6a35"
down_revision: str | Sequence[str] | None = "7b2e9f4c6a18"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

TENANT = "NULLIF(current_setting('app.tenant_id', true), '')::uuid"
RECORD = "NULLIF(current_setting('app.support_read', true), '')::uuid"
SAFE = "SET search_path = pg_catalog, pg_temp SET timezone = 'UTC'"
SLOT = 5  # seconds of a key, which is also good for as long before and after them, for the clocks of the two servers

FIRST = ("forecast_runs", "data_loads", "data_quality")
SECOND = (
    *("plan_versions", "forecast_schedules", "settings", "agents", "source_mappings"),
    *("source_mapping_versions", "webhooks", "webhook_deliveries"),
)
THIRD = ("run_numbers", "plan_numbers")

TABLES = (
    """
    CREATE TABLE tenancy.support_seeds (
        tenant_id uuid NOT NULL,
        access_id uuid NOT NULL,
        seed bytea NOT NULL CHECK (octet_length(seed) = 32),
        PRIMARY KEY (tenant_id, access_id),
        FOREIGN KEY (tenant_id, access_id) REFERENCES tenancy.support_accesses (tenant_id, id)
    )
    """,
    """
    CREATE TABLE tenancy.support_logins (
        purpose text PRIMARY KEY CHECK (purpose IN ('reader', 'writer')),
        login text NOT NULL CHECK (login <> ''),
        password text NOT NULL CHECK (char_length(password) >= 32),
        made_at timestamptz NOT NULL DEFAULT now()
    )
    """,
)

# Runs as the owner, bound to the row's tenant, which row-level security has accepted by then. `gen_random_uuid` is as
# random as the server's keys: 122 bits each.
SEEDS = f"""
CREATE FUNCTION tenancy.support_access_seed() RETURNS trigger LANGUAGE plpgsql SECURITY DEFINER {SAFE} AS $$
BEGIN
    IF NEW.answer = 'approved' AND OLD.answer IS NULL AND NEW.list_version >= 3 THEN
        INSERT INTO tenancy.support_seeds (tenant_id, access_id, seed)
        VALUES (NEW.tenant_id, NEW.id, uuid_send(gen_random_uuid()) || uuid_send(gen_random_uuid()));
        INSERT INTO core.due_work (tenant_id, kind, item_id, due_at)
        VALUES (NEW.tenant_id, 'support-keys', NEW.id::text, clock_timestamp());
    ELSIF NEW.ended_at IS NOT NULL AND OLD.ended_at IS NULL THEN
        DELETE FROM tenancy.support_seeds WHERE tenant_id = NEW.tenant_id AND access_id = NEW.id;
        DELETE FROM core.due_work
        WHERE tenant_id = NEW.tenant_id AND kind = 'support-keys' AND item_id = NEW.id::text;
    END IF;
    RETURN NULL;
END
$$
"""  # noqa: S608 - module constants only

# As d7a4c2e81b56 made it, whose comments and those of 3f7a9c1e5d24 say why each condition is there.
READING = f"""
CREATE OR REPLACE FUNCTION support.reading(what text) RETURNS uuid LANGUAGE plpgsql STABLE SECURITY DEFINER {SAFE} AS $$
DECLARE
    tenant uuid := {TENANT};
    record_id uuid := {RECORD};
    clock timestamptz := clock_timestamp();
    earliest timestamptz := clock - interval '30 seconds';
    latest timestamptz := clock + interval '5 seconds';
    reader text;
    access text;
    {{since}}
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
          AND a.list_version >= list
    );
END
$$
"""  # noqa: S608 - module constants only

# Granted to no role. The seed goes in twice, as in an HMAC: a key says nothing of the next one. The `k` makes every key
# a word: ClickHouse would read a setting of digits as a number.
KEY_OF = f"""
CREATE FUNCTION support.key_of(seed bytea, what text, slot bigint) RETURNS text LANGUAGE sql IMMUTABLE {SAFE} AS $$
    SELECT 'k' || encode(sha256(seed || sha256(seed || convert_to(what || ':' || slot::text, 'UTF8'))), 'hex')
$$
"""

NUMBER_KEY = f"""
CREATE FUNCTION support.number_key(what text) RETURNS TABLE (login text, password text, key text)
LANGUAGE plpgsql STABLE SECURITY DEFINER {SAFE} AS $$
DECLARE
    tenant uuid := support.reading(what);
    clock timestamptz := clock_timestamp();
    earliest timestamptz := clock - interval '30 seconds';
    latest timestamptz := clock + interval '5 seconds';
    found_seed bytea;
BEGIN
    IF tenant IS NULL OR what NOT IN ('run_numbers', 'plan_numbers') THEN
        RETURN;
    END IF;
    SELECT s.seed INTO found_seed FROM audit.events e
    JOIN tenancy.support_seeds s ON s.tenant_id = e.tenant_id AND s.access_id::text = e.target_id
    WHERE e.tenant_id = tenant AND e.occurred_at > earliest AND e.occurred_at < latest AND e.id = {RECORD};
    IF NOT FOUND THEN
        RETURN;
    END IF;
    RETURN QUERY SELECT l.login, l.password,
                        support.key_of(found_seed, what, floor(extract(epoch FROM clock) / {SLOT})::bigint)
                 FROM tenancy.support_logins l WHERE l.purpose = 'reader';
END
$$
"""  # noqa: S608 - module constants only

# The hashes of every key that the access will have, from now on: one for each slot and each thing. None is good after
# the access's time.
KEY_HASHES = f"""
CREATE FUNCTION support.key_hashes(access uuid)
RETURNS TABLE (what text, key_hash text, valid_from timestamptz, valid_until timestamptz)
LANGUAGE sql STABLE SECURITY DEFINER {SAFE} AS $$
    SELECT thing, encode(sha256(convert_to(support.key_of(s.seed, thing, slot), 'UTF8')), 'hex'),
           to_timestamp((slot - 1) * {SLOT}), least(to_timestamp((slot + 2) * {SLOT}), a.ends_at)
    FROM tenancy.support_accesses a
    JOIN tenancy.support_seeds s ON s.tenant_id = a.tenant_id AND s.access_id = a.id
    JOIN tenancy.tenants t ON t.id = a.tenant_id
    CROSS JOIN unnest(ARRAY['run_numbers', 'plan_numbers']) thing
    CROSS JOIN LATERAL generate_series(
        floor(extract(epoch FROM statement_timestamp()) / {SLOT})::bigint,
        floor(extract(epoch FROM a.ends_at) / {SLOT})::bigint
    ) slot
    WHERE a.tenant_id = {TENANT} AND a.id = access AND a.answer = 'approved' AND a.ended_at IS NULL
      AND a.ends_at > statement_timestamp() AND t.status = 'active'
$$
"""  # noqa: S608 - module constants only

WRITER_LOGIN = f"""
CREATE FUNCTION support.writer_login() RETURNS TABLE (login text, password text)
LANGUAGE sql STABLE SECURITY DEFINER {SAFE} AS $$
    SELECT l.login, l.password FROM tenancy.support_logins l WHERE l.purpose = 'writer'
$$
"""  # noqa: S608 - module constants only

# What is loaded, one row for each run and each plan version. No number of a series, nobody's id and no comment.
VIEWS = {
    "run_numbers": """
        SELECT r.id, r.snapshot_id, r.horizon, s.grain -> 'keys' AS keys, s.grain ->> 'bucket' AS bucket,
               p.loaded_at, x.pruned_at
        FROM forecasting.runs r
        LEFT JOIN LATERAL (
            SELECT * FROM ingestion.demand_snapshots one
            WHERE one.tenant_id = r.tenant_id AND one.id = r.snapshot_id LIMIT 1
        ) s ON true
        LEFT JOIN LATERAL (
            SELECT * FROM forecasting.run_projections one
            WHERE one.tenant_id = r.tenant_id AND one.run_id = r.id LIMIT 1
        ) p ON true
        LEFT JOIN LATERAL (
            SELECT * FROM forecasting.pruned_projections one
            WHERE one.tenant_id = r.tenant_id AND one.run_id = r.id LIMIT 1
        ) x ON true
    """,
    # As the grid finds them (planning's `get_run_periods` and `progress`): the edits up to `applied_seq` have ended,
    # those up to `folded_seq` are also added up, and `failed_seqs` are the ones after it that changed nothing.
    "plan_numbers": """
        SELECT v.id, v.run_id, v.revision, l.first_period, l.periods, l.bucket, l.demand_types, l.by_code, l.loaded_at,
               f.code AS failure_code, f.failed_at,
               CASE WHEN e.waiting IS NULL THEN e.last ELSE e.waiting - 1 END AS applied_seq, e.last AS last_seq,
               d.seq AS folded_seq, e.failed AS failed_seqs
        FROM planning.plan_versions v
        LEFT JOIN LATERAL (
            SELECT * FROM planning.grid_loads one
            WHERE one.tenant_id = v.tenant_id AND one.kind = 'run' AND one.target_id = v.run_id
              AND one.demand_types IS NOT NULL LIMIT 1
        ) l ON true
        LEFT JOIN LATERAL (
            SELECT * FROM planning.grid_load_failures one
            WHERE one.tenant_id = v.tenant_id AND one.plan_version_id = v.id LIMIT 1
        ) f ON true
        CROSS JOIN LATERAL (
            SELECT coalesce(max(one.seq), 0) AS seq FROM planning.adjustment_folds one
            WHERE one.tenant_id = v.tenant_id AND one.plan_version_id = v.id
        ) d
        CROSS JOIN LATERAL (
            SELECT coalesce(max(one.seq), 0) AS last,
                   min(one.seq) FILTER (WHERE one.status = 'pending') AS waiting,
                   coalesce(array_agg(one.seq) FILTER (WHERE one.status = 'failed' AND one.seq > d.seq), '{}') AS failed
            FROM planning.adjustments one WHERE one.tenant_id = v.tenant_id AND one.plan_version_id = v.id
        ) e
    """,
}
ROWS = {"run_numbers": "r", "plan_numbers": "v"}  # the table whose rows each view shows


def _since(*lists: Sequence[str]) -> str:
    known = "\n        ".join(
        f"WHEN what IN ({', '.join(repr(view) for view in views)}) THEN {version}"
        for version, views in enumerate(lists, start=1)
    )
    return (
        f"list smallint := CASE\n        {known}\n    END;  -- null, which nothing covers, for one it does not know"
    )


def _versions(newest: int) -> None:
    op.execute(
        "ALTER TABLE tenancy.support_accesses DROP CONSTRAINT support_accesses_list, "
        f"ADD CONSTRAINT support_accesses_list CHECK (list_version BETWEEN 1 AND {newest})"
    )


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    for table in TABLES:
        op.execute(table)
    for statement in tenant_isolation_statements("support_seeds", schema="tenancy"):
        op.execute(statement)
    _versions(3)
    op.execute(SEEDS)
    op.execute("REVOKE ALL ON FUNCTION tenancy.support_access_seed() FROM PUBLIC")
    op.execute(
        "CREATE TRIGGER support_access_seed AFTER UPDATE ON tenancy.support_accesses "
        "FOR EACH ROW EXECUTE FUNCTION tenancy.support_access_seed()"
    )
    op.execute(READING.format(since=_since(FIRST, SECOND, THIRD)))
    for function in (KEY_OF, NUMBER_KEY, KEY_HASHES, WRITER_LOGIN):
        op.execute(function)
    op.execute(
        "REVOKE ALL ON FUNCTION support.key_of(bytea, text, bigint), support.number_key(text), "
        "support.key_hashes(uuid), support.writer_login() FROM PUBLIC"
    )
    op.execute("GRANT EXECUTE ON FUNCTION support.number_key(text) TO console_rt")
    op.execute("GRANT USAGE ON SCHEMA support TO worker_rt")
    op.execute("GRANT EXECUTE ON FUNCTION support.key_hashes(uuid), support.writer_login() TO worker_rt")
    for name, query in VIEWS.items():
        op.execute(
            f"CREATE VIEW support.{name} WITH (security_barrier) AS {query} "
            f"WHERE {ROWS[name]}.tenant_id = (SELECT support.reading('{name}'))"
        )
        op.execute(f"GRANT SELECT ON support.{name} TO console_rt")


def downgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    for name in VIEWS:
        op.execute(f"DROP VIEW support.{name}")
    op.execute(
        "DROP FUNCTION support.writer_login(), support.key_hashes(uuid), support.number_key(text), "
        "support.key_of(bytea, text, bigint)"
    )
    op.execute("REVOKE USAGE ON SCHEMA support FROM worker_rt")
    op.execute(READING.format(since=_since(FIRST, SECOND)))
    op.execute("DROP TRIGGER support_access_seed ON tenancy.support_accesses")
    op.execute("DROP FUNCTION tenancy.support_access_seed()")
    op.execute("DROP TABLE tenancy.support_seeds")
    op.execute("DROP TABLE tenancy.support_logins")
    op.execute("DELETE FROM core.due_work WHERE kind = 'support-keys'")
    # An access approved for version 3 shows what version 2 has.
    op.execute("ALTER TABLE tenancy.support_accesses DISABLE TRIGGER USER, NO FORCE ROW LEVEL SECURITY")
    op.execute("UPDATE tenancy.support_accesses SET list_version = 2 WHERE list_version = 3")
    op.execute("ALTER TABLE tenancy.support_accesses ENABLE TRIGGER USER, FORCE ROW LEVEL SECURITY")
    _versions(2)
