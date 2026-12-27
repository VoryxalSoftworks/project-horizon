"""audit: the address and the browser of an event go 6 months after it (issue #498, ADR-0029).

- `audit.events` gets three columns:
  - `address_salt`, 32 random bytes of an event that has an address or a browser;
  - `address_proof`, a SHA-256 over the salt, the address and the browser;
  - `hash_format`: 2, and 1 for the events there were before. A locked digest may hold a hash of theirs from which an
    address could be guessed, but for the request and trace ids, which are random: those two go with the address, and
    the proof covers them.
- A trigger makes the salt and the proof of each event that is inserted, whatever the statement gives. A constraint
  keeps an address from being there without a salt, by which what is due is found.
- `audit.address_retention()`: how long, 6 months. `tenancy.certificate_facts` reads it too.
- `audit.clear_addresses(max_rows, caller_clock)`: takes the address, the browser and the salt from the bound tenant's
  events that are older than that by both clocks, the oldest first and at most `max_rows` a call. The proof stays, so
  that the integrity check still proves the rest of the event. It does nothing while the tenant is on hold. Only
  `audit_rt` may execute it. No role gains an `UPDATE`.
- The daily audit of a tenant ends when its erasure begins, but its events stay. `tenancy.look_at_erased(caller_clock)`
  clears them from then on, calls `tenancy.expire_erased` once the tenant is erased, and says when to look again. The
  scheduler calls it as `api_rt`. Its row of `core.due_work` is written when the erasure begins, so that table is one of
  those an erasure leaves, with this one row.
- The months of the log are vacuumed whenever a row of theirs changed. By default PostgreSQL waits until a fifth of
  the table changed, and the old version of a cleared row would stay on the disk. A migration that adds months sets the
  same two parameters.

A downgrade is refused once an address was cleared: without the proof nothing would tell that from tampering. The days
sealed since this migration cannot be checked by the code from before it.

Revision ID: b5f1d2c7a983
Revises: 9d3b6c1e8f47
Create Date: 2026-12-26 20:00:00
"""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op

from horizon.core.db_roles import API, AUDITOR

revision: str = "b5f1d2c7a983"
down_revision: str | Sequence[str] | None = "9d3b6c1e8f47"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

TENANT = "NULLIF(current_setting('app.tenant_id', true), '')::uuid"
SAFE = "SET search_path = pg_catalog, pg_temp SET timezone = 'UTC'"
REFUSED = "USING ERRCODE = 'TE001'"
# The lock that making a hold takes (tenancy.retention_hold_waits): a hold is seen, or waits until this is done.
HOLD_LOCK = "PERFORM pg_advisory_xact_lock(hashtextextended('forecasting.run_pins:' || tenant::text, 0));"

COLUMNS = (
    "ADD COLUMN address_salt bytea",
    "ADD COLUMN address_proof bytea",
    "ADD COLUMN hash_format smallint NOT NULL DEFAULT 1",  # the events there are
    "ALTER COLUMN hash_format SET DEFAULT 2",
)
CONSTRAINTS = {
    "events_hash_format": "hash_format IN (1, 2)",
    "events_address_salt": "octet_length(address_salt) = 32 AND address_proof IS NOT NULL OR address_salt IS NULL",
    "events_address_proof": "octet_length(address_proof) = 32",
    "events_address_salted": "address_salt IS NOT NULL OR (ip IS NULL AND user_agent IS NULL)",
}

# The bytes of horizon.modules.audit.domain.address, which computes the proof again to check it. A value goes in with
# its length first, and ffffffff stands for none.
FIELD = r"""
CREATE FUNCTION audit.hash_field(value bytea) RETURNS bytea LANGUAGE sql IMMUTABLE PARALLEL SAFE AS $$
    SELECT coalesce(int4send(octet_length(value)) || value, '\xffffffff'::bytea)
$$
"""
PROOF = f"""
CREATE FUNCTION audit.address_proof(
    hash_format smallint, salt bytea, ip inet, user_agent text, request_id text, trace_id text
) RETURNS bytea LANGUAGE sql IMMUTABLE {SAFE} AS $$
    SELECT sha256(
        convert_to('horizon-audit-address-v2', 'UTF8') || audit.hash_field(salt) || audit.hash_field(inet_send(ip))
        || audit.hash_field(convert_to(user_agent, 'UTF8'))
        || CASE WHEN hash_format = 1 THEN audit.hash_field(convert_to(request_id, 'UTF8'))
                                          || audit.hash_field(convert_to(trace_id, 'UTF8'))
                ELSE ''::bytea END
    )
$$
"""
SALT = "uuid_send(gen_random_uuid()) || uuid_send(gen_random_uuid())"  # 244 bits from the server's strong generator
PROVE = f"""
CREATE FUNCTION audit.prove_address() RETURNS trigger LANGUAGE plpgsql SECURITY DEFINER {SAFE} AS $$
BEGIN
    NEW.hash_format := 2;
    NEW.address_salt := NULL;
    NEW.address_proof := NULL;
    IF NEW.ip IS NOT NULL OR NEW.user_agent IS NOT NULL THEN
        NEW.address_salt := {SALT};
        NEW.address_proof := audit.address_proof(2::smallint, NEW.address_salt, NEW.ip, NEW.user_agent, NULL, NULL);
    END IF;
    RETURN NEW;
END
$$
"""

RETENTION = """
CREATE FUNCTION audit.address_retention() RETURNS interval LANGUAGE sql IMMUTABLE AS $$ SELECT interval '6 months' $$
"""
# Never early: the period is taken from the earlier of the two clocks, and a day that the earlier month does not have
# becomes its last one, which only makes an event wait.
CLEAR = f"""
CREATE FUNCTION audit.clear_addresses(max_rows integer, caller_clock timestamptz)
RETURNS TABLE (outcome text, cleared integer)
LANGUAGE plpgsql SECURITY DEFINER {SAFE}
AS $$
DECLARE
    tenant uuid := {TENANT};
    due timestamptz := least(now(), caller_clock) - audit.address_retention();
BEGIN
    IF tenant IS NULL THEN
        RAISE EXCEPTION 'no tenant is bound' USING ERRCODE = '42501';
    END IF;
    -- RLS binds the owner only while it is neither a superuser nor BYPASSRLS: refuse to run otherwise.
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = current_user AND (rolsuper OR rolbypassrls)) THEN
        RAISE EXCEPTION 'the owner of this function must be bound by row-level security' USING ERRCODE = '42501';
    END IF;
    IF max_rows IS NULL OR max_rows NOT BETWEEN 1 AND 10000 THEN
        RAISE EXCEPTION 'max_rows must be between 1 and 10000' USING ERRCODE = '22023';
    END IF;
    IF caller_clock IS NULL OR caller_clock NOT BETWEEN now() - interval '1 day' AND now() + interval '1 day' THEN
        RAISE EXCEPTION 'the clocks of the caller and the database differ: nothing is cleared'
            USING ERRCODE = '22023';
    END IF;
    -- Any other level reads as of the transaction's start, and would not see a hold made since.
    IF current_setting('transaction_isolation') <> 'read committed' THEN
        RAISE EXCEPTION 'the transaction must be read committed' USING ERRCODE = '25001';
    END IF;
    {HOLD_LOCK}
    cleared := 0;
    IF EXISTS (SELECT 1 FROM tenancy.retention_holds h WHERE h.tenant_id = tenant) THEN
        outcome := 'held';
        RETURN NEXT;
        RETURN;
    END IF;
    UPDATE audit.events e
    SET ip = NULL, user_agent = NULL, address_salt = NULL,
        request_id = CASE WHEN e.hash_format = 1 THEN NULL ELSE e.request_id END,
        trace_id = CASE WHEN e.hash_format = 1 THEN NULL ELSE e.trace_id END
    FROM (
        SELECT d.occurred_at, d.id FROM audit.events d
        WHERE d.tenant_id = tenant AND d.address_salt IS NOT NULL AND d.occurred_at <= due
        ORDER BY d.occurred_at, d.id LIMIT max_rows
    ) old
    WHERE e.tenant_id = tenant AND e.occurred_at = old.occurred_at AND e.id = old.id;
    GET DIAGNOSTICS cleared = ROW_COUNT;
    outcome := 'cleared';
    RETURN NEXT;
END
$$
"""  # noqa: S608

KEPT = ("audit.events", "billing.usage_daily", "billing.usage_warnings")
KEPT += ("tenancy.closings", "tenancy.erasures", "tenancy.retention_holds")

# From here to `CERTIFY_BEFORE`: the functions of 9d3b6c1e8f47 that change here, word for word but for `then`.
BOUND = """
    IF tenant IS NULL THEN
        RAISE EXCEPTION 'no tenant is bound' USING ERRCODE = '42501';
    END IF;
    -- RLS binds the owner only while it is neither a superuser nor BYPASSRLS: refuse to run otherwise.
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = current_user AND (rolsuper OR rolbypassrls)) THEN
        RAISE EXCEPTION 'the owner of this function must be bound by row-level security' USING ERRCODE = '42501';
    END IF;
"""
TIMED = f"""{BOUND}
    IF caller_clock IS NULL OR caller_clock NOT BETWEEN now() - interval '1 day' AND now() + interval '1 day' THEN
        RAISE EXCEPTION 'the clocks of the caller and the database differ: nothing is erased' {REFUSED};
    END IF;
    IF current_setting('transaction_isolation') <> 'read committed' THEN
        RAISE EXCEPTION 'the transaction must be read committed' USING ERRCODE = '25001';
    END IF;
    PERFORM pg_advisory_xact_lock(hashtextextended('forecasting.run_pins:' || tenant::text, 0));
"""  # noqa: S608
GUARDS = f"""{TIMED}
    IF EXISTS (SELECT 1 FROM tenancy.retention_holds h WHERE h.tenant_id = tenant) THEN
        RAISE EXCEPTION 'the tenant is on hold: nothing is erased until retention-hold --release' {REFUSED};
    END IF;
"""  # noqa: S608
BEGUN = f"""
    IF NOT EXISTS (SELECT 1 FROM tenancy.tenants t WHERE t.id = tenant AND t.status = 'erasing') THEN
        RAISE EXCEPTION 'the erasure of this tenant has not begun, or is over' {REFUSED};
    END IF;
"""  # noqa: S608
ERASING = GUARDS + BEGUN
NOTHING_LEFT = f"""
    left_over := tenancy.table_left_over(tenant);
    IF left_over IS NOT NULL THEN
        RAISE EXCEPTION '% still has rows of the tenant: run tenant-erase again', left_over {REFUSED};
    END IF;
"""


def begin_erasure(then: str) -> str:
    return f"""
CREATE OR REPLACE FUNCTION tenancy.begin_erasure(
    closing uuid, slug_given text, reference_given text, other_stores jsonb, caller_clock timestamptz
) RETURNS void
LANGUAGE plpgsql SECURITY DEFINER {SAFE}
AS $$
DECLARE
    tenant uuid := {TENANT};
    found_status text;
    found_slug text;
    closed tenancy.closings;
    in_tables jsonb;
BEGIN
    {GUARDS}
    -- The lock of the commands that close and reopen a tenant (closings_table.lock_closing).
    PERFORM pg_advisory_xact_lock(hashtextextended('tenancy.closing:' || tenant::text, 0));
    SELECT t.status, t.slug INTO found_status, found_slug FROM tenancy.tenants t WHERE t.id = tenant FOR UPDATE;
    IF found_status IS DISTINCT FROM 'closing' THEN
        RAISE EXCEPTION 'the tenant is not closed, or its erasure has begun' {REFUSED};
    END IF;
    IF found_slug IS DISTINCT FROM slug_given THEN
        RAISE EXCEPTION 'the slug is not this tenant''s' {REFUSED};
    END IF;
    SELECT c.* INTO closed FROM tenancy.closings c
    WHERE c.tenant_id = tenant AND c.id = closing AND c.reopened_at IS NULL;
    IF closed.id IS NULL THEN
        RAISE EXCEPTION 'the closing is not the one this tenant is in' {REFUSED};
    END IF;
    IF closed.reference IS DISTINCT FROM reference_given THEN
        RAISE EXCEPTION 'the reference is not that of the closing' {REFUSED};
    END IF;
    IF closed.erase_after > clock_timestamp() THEN
        RAISE EXCEPTION 'the waiting period ends at % UTC', to_char(closed.erase_after, 'YYYY-MM-DD HH24:MI') {REFUSED};
    END IF;
    IF jsonb_typeof(other_stores) IS DISTINCT FROM 'object'
       OR NOT other_stores ?& ARRAY['clickhouse', 'lake', 'identity_provider'] THEN
        RAISE EXCEPTION 'what the other stores hold was not counted' {REFUSED};
    END IF;
    SELECT jsonb_object_agg(s.table_name, s.total) INTO in_tables FROM (
        SELECT r.table_name, sum(r.row_count) AS total FROM tenancy.count_tenant_rows() r GROUP BY r.table_name
    ) s;
    INSERT INTO tenancy.erasures (tenant_id, closing_id, begun_at, found_at, held)
    VALUES (tenant, closing, clock_timestamp(), clock_timestamp(),
            other_stores || jsonb_build_object('postgresql', in_tables));
    UPDATE tenancy.tenants t SET status = 'erasing' WHERE t.id = tenant;
    DELETE FROM core.due_work d WHERE d.tenant_id = tenant;  -- nothing scheduled starts from here on
    {then}
END
$$
"""  # noqa: S608


def end_erasure_look(then: str) -> str:
    return f"""
CREATE OR REPLACE FUNCTION tenancy.end_erasure_look(caller_clock timestamptz) RETURNS timestamptz
LANGUAGE plpgsql SECURITY DEFINER {SAFE}
AS $$
DECLARE
    tenant uuid := {TENANT};
    left_over text;
    since timestamptz;
BEGIN
    {ERASING}
    {NOTHING_LEFT}
    {then}
    UPDATE tenancy.erasures e SET erased_at = coalesce(e.erased_at, clock_timestamp()) WHERE e.tenant_id = tenant
    RETURNING e.erased_at INTO since;
    RETURN since;
END
$$
"""  # noqa: S608


def certify_erasure(then: str) -> str:
    return f"""
CREATE OR REPLACE FUNCTION tenancy.certify_erasure(sha256 text, caller_clock timestamptz) RETURNS timestamptz
LANGUAGE plpgsql SECURITY DEFINER {SAFE}
AS $$
DECLARE
    tenant uuid := {TENANT};
    at timestamptz;
BEGIN
    PERFORM tenancy.certificate_facts(caller_clock);
    UPDATE tenancy.erasures e SET certified_at = clock_timestamp(), certificate_sha256 = sha256
    WHERE e.tenant_id = tenant RETURNING e.certified_at INTO at;
    UPDATE tenancy.tenants t
    SET status = 'erased', name = 'erased', slug = 'erased-' || replace(t.id::text, '-', '') WHERE t.id = tenant;
    {then}
    RETURN at;
END
$$
"""  # noqa: S608


CERTIFY_BEFORE = """
    INSERT INTO core.due_work (tenant_id, kind, item_id, due_at)
    VALUES (tenant, 'erased-records', 'records', date_trunc('month', at) + interval '1 month');
"""
# The one row of due work that a tenant keeps once its erasure began. Its daily audit of today cleared what was due.
LOOK_TOMORROW = """
    INSERT INTO core.due_work (tenant_id, kind, item_id, due_at)
    VALUES (tenant, 'erased-records', 'records', now() + interval '1 day')
    ON CONFLICT (tenant_id, kind, item_id) DO NOTHING;
"""
# The table is one of those that the erasure leaves, so whatever else comes into it goes here.
ONLY_THAT_ROW = "DELETE FROM core.due_work d WHERE d.tenant_id = tenant AND d.kind <> 'erased-records';"

# `tenancy.expire_erased` stays as it is. The scheduler of the version before calls it while a deploy replaces the pods.
LOOK = f"""
CREATE FUNCTION tenancy.look_at_erased(caller_clock timestamptz) RETURNS timestamptz
LANGUAGE plpgsql SECURITY DEFINER {SAFE}
AS $$
DECLARE
    tenant uuid := {TENANT};
    found_status text;
    gone integer;
BEGIN
    {TIMED}
    SELECT t.status INTO found_status FROM tenancy.tenants t WHERE t.id = tenant;
    IF found_status IS NULL OR found_status NOT IN ('erasing', 'erased') THEN
        RETURN NULL;  -- the row is for a tenant whose erasure began, and only that writes it
    END IF;
    SELECT c.cleared INTO gone FROM audit.clear_addresses(5000, caller_clock) c;  -- none while the tenant is on hold
    IF gone = 5000 THEN
        RETURN now() + interval '1 minute';
    END IF;
    IF found_status = 'erased' AND tenancy.expire_erased(caller_clock) THEN
        RETURN NULL;  -- the tenant's row is gone, and that of core.due_work with it
    END IF;
    -- Daily while an address waits for its day, or an event may still be written; then monthly.
    IF found_status = 'erasing' OR EXISTS (
        SELECT 1 FROM audit.events e WHERE e.tenant_id = tenant AND e.address_salt IS NOT NULL
    ) THEN
        RETURN now() + interval '1 day';
    END IF;
    RETURN date_trunc('month', now()) + interval '1 month';
END
$$
"""  # noqa: S608
LOOK_SIGNATURE = "tenancy.look_at_erased(timestamptz)"


def _vacuum(settings: str) -> str:
    return f"""
        DO $$ DECLARE month name; BEGIN
            FOR month IN SELECT partition_name FROM audit.event_months() LOOP
                EXECUTE format('ALTER TABLE audit.%I {settings}', month);
            END LOOP;
        END $$
    """  # noqa: S608


def _kept_after_erasure(*tables: str) -> str:
    rows = ", ".join(f"('{table}')" for table in tables)
    head = "CREATE OR REPLACE FUNCTION tenancy.kept_after_erasure() RETURNS SETOF text LANGUAGE sql IMMUTABLE AS $$"
    return f"{head} VALUES {rows} $$"


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.execute(f"ALTER TABLE audit.events {', '.join(COLUMNS)}")
    for function in (FIELD, PROOF, PROVE, RETENTION, CLEAR):
        op.execute(function)
    # The owner sees every tenant's events only while row-level security is not forced on it.
    op.execute("ALTER TABLE audit.events NO FORCE ROW LEVEL SECURITY")
    op.execute(f"UPDATE audit.events SET address_salt = {SALT} WHERE ip IS NOT NULL OR user_agent IS NOT NULL")  # noqa: S608
    op.execute(
        "UPDATE audit.events SET address_proof = "
        "audit.address_proof(hash_format, address_salt, ip, user_agent, request_id, trace_id) "
        "WHERE address_salt IS NOT NULL"
    )
    op.execute("ALTER TABLE audit.events FORCE ROW LEVEL SECURITY")
    for name, condition in CONSTRAINTS.items():
        op.execute(f"ALTER TABLE audit.events ADD CONSTRAINT {name} CHECK ({condition})")
    op.execute(
        "CREATE TRIGGER prove_address BEFORE INSERT ON audit.events FOR EACH ROW EXECUTE FUNCTION audit.prove_address()"
    )
    op.execute(
        "CREATE INDEX ix_events_address ON audit.events (tenant_id, occurred_at, id) WHERE address_salt IS NOT NULL"
    )
    op.execute(_vacuum("SET (autovacuum_vacuum_scale_factor = 0, autovacuum_vacuum_threshold = 0)"))
    for signature in (
        "audit.hash_field(bytea)",
        "audit.address_proof(smallint, bytea, inet, text, text, text)",
        "audit.prove_address()",
        "audit.address_retention()",
        "audit.clear_addresses(integer, timestamptz)",
    ):
        op.execute(f"REVOKE ALL ON FUNCTION {signature} FROM PUBLIC")
    op.execute(f"GRANT EXECUTE ON FUNCTION audit.clear_addresses(integer, timestamptz) TO {AUDITOR}")

    for changed in (
        _kept_after_erasure(*KEPT, "core.due_work"),
        begin_erasure(LOOK_TOMORROW),
        end_erasure_look(ONLY_THAT_ROW),
        certify_erasure(ONLY_THAT_ROW + LOOK_TOMORROW),
    ):
        op.execute(changed)
    op.execute(LOOK)
    op.execute(f"REVOKE ALL ON FUNCTION {LOOK_SIGNATURE} FROM PUBLIC")
    op.execute(f"GRANT EXECUTE ON FUNCTION {LOOK_SIGNATURE} TO {API}")
    # Of the tenants whose erasure began before. Tomorrow, when the scheduler that clears addresses is there: the one
    # before it would put an earlier look off for a month.
    op.execute("ALTER TABLE tenancy.tenants NO FORCE ROW LEVEL SECURITY")
    op.execute(
        "INSERT INTO core.due_work (tenant_id, kind, item_id, due_at) "
        "SELECT id, 'erased-records', 'records', now() + interval '1 day' FROM tenancy.tenants "
        "WHERE status IN ('erasing', 'erased') "
        "ON CONFLICT (tenant_id, kind, item_id) DO UPDATE SET due_at = excluded.due_at, leased_until = NULL"
    )
    op.execute("ALTER TABLE tenancy.tenants FORCE ROW LEVEL SECURITY")


def downgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.execute("ALTER TABLE audit.events NO FORCE ROW LEVEL SECURITY")
    op.execute(
        "DO $$ BEGIN IF EXISTS (SELECT 1 FROM audit.events WHERE address_proof IS NOT NULL AND address_salt IS NULL) "
        "THEN RAISE EXCEPTION 'addresses were cleared: without the proofs, that would look like tampering'; "
        "END IF; END $$"
    )
    op.execute("ALTER TABLE audit.events FORCE ROW LEVEL SECURITY")
    op.execute(f"DROP FUNCTION {LOOK_SIGNATURE}")
    for before in (
        _kept_after_erasure(*KEPT),
        begin_erasure(""),
        end_erasure_look(""),
        certify_erasure(CERTIFY_BEFORE),
    ):
        op.execute(before)
    op.execute(_vacuum("RESET (autovacuum_vacuum_scale_factor, autovacuum_vacuum_threshold)"))
    op.execute("DROP INDEX audit.ix_events_address")
    op.execute("DROP TRIGGER prove_address ON audit.events")
    for name in CONSTRAINTS:
        op.execute(f"ALTER TABLE audit.events DROP CONSTRAINT {name}")
    for signature in (
        "audit.clear_addresses(integer, timestamptz)",
        "audit.address_retention()",
        "audit.prove_address()",
        "audit.address_proof(smallint, bytea, inet, text, text, text)",
        "audit.hash_field(bytea)",
    ):
        op.execute(f"DROP FUNCTION {signature}")
    op.execute("ALTER TABLE audit.events DROP COLUMN address_salt, DROP COLUMN address_proof, DROP COLUMN hash_format")
