"""tenancy: erase the rows of a closed tenant (issue #462, ADR-0028)

- `tenancy.erasures` has one row per tenant whose erasure began: when, what each store held, when something was last
  found, and since when nothing is left. `offboard_rt` reads it. Only the functions here write it.
- `tenancy.begin_erasure(...)` moves a tenant from `closing` to `erasing`, after which nothing reopens it. It refuses
  unless the closing's id and reference and the tenant's slug are those of the bound tenant's open closing, the
  waiting period is over by the database's clock, and no retention hold is there.
- `tenancy.erase_rows(max_rows, caller_clock)` deletes the bound tenant's rows, at most `max_rows` of one table a call.
  The tables come from the catalog: every one with a `tenant_id`, but those of `tenancy.kept_after_erasure()`. The
  caller names no table and no tenant, so a new table is erased with nothing to add.
- `tenancy.continue_erasure(any_found, caller_clock)`: asked before each piece of another store is deleted. It refuses
  while the tenant is on hold, and records that something was found.
- `tenancy.end_erasure_look(caller_clock)`: records that nothing is left, after looking at every table itself.
- `tenancy.certificate_facts(caller_clock)`: what the certificate says about the database. It refuses until nothing was
  found for 7 days, while a table still has a row, and while no rule clears the addresses of the audit log
  (`audit.address_retention()`, which #498 brings).
- `tenancy.certify_erasure(sha256, caller_clock)`: asks the same again, keeps the hash of the certificate, takes the
  name and the slug from the tenant's row, and makes `tenancy.expire_erased` due each month.
- `tenancy.expire_erased(caller_clock)`: deletes the kept usage records past their 5 years and, once the certificate is
  5 years old and nothing else is left, the tenant's last rows. The scheduler calls it as `api_rt`.
- `tenancy.known_users()`: the ids of the users that the tenant's log and members name.
- `tenancy.count_tenant_rows()`: how many rows of the bound tenant each table has. It deletes nothing.

All are `SECURITY DEFINER`. Only `offboard_rt` may execute them, but for `expire_erased`, and it holds no `DELETE`. Like
those of #463, they refuse without a bound tenant and for an owner that row-level security would not bind; the ones that
write also refuse a caller whose clock is a day away and a transaction that is not read committed. A refusal has the
SQLSTATE `TE001` and a message for the operator.

The policies that let a runtime role delete only delivered events and expired grants bind the owner too: a pending
event would stay for good, and no error would say so. They now leave out the owner, who could drop them anyway.

Revision ID: 9d3b6c1e8f47
Revises: 7c3e9a1d5f84
Create Date: 2026-12-26 18:00:00
"""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op

from horizon.core.db_roles import API, OFFBOARD, OWNER
from horizon.core.tenant_tables import tenant_isolation_statements

revision: str = "9d3b6c1e8f47"
down_revision: str | Sequence[str] | None = "7c3e9a1d5f84"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

TENANT = "NULLIF(current_setting('app.tenant_id', true), '')::uuid"
SAFE = "SET search_path = pg_catalog, pg_temp SET timezone = 'UTC'"
REFUSED = "USING ERRCODE = 'TE001'"

BOUND = """
    IF tenant IS NULL THEN
        RAISE EXCEPTION 'no tenant is bound' USING ERRCODE = '42501';
    END IF;
    -- RLS binds the owner only while it is neither a superuser nor BYPASSRLS: refuse to run otherwise.
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = current_user AND (rolsuper OR rolbypassrls)) THEN
        RAISE EXCEPTION 'the owner of this function must be bound by row-level security' USING ERRCODE = '42501';
    END IF;
"""
# The lock is the one that making a hold takes (tenancy.retention_hold_waits): a hold is seen here, or waits for this.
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

# Why each is kept: horizon.core.retention.KEPT_AFTER_ERASURE. A test compares the two.
KEPT = """
CREATE FUNCTION tenancy.kept_after_erasure() RETURNS SETOF text LANGUAGE sql IMMUTABLE AS $$
    VALUES ('audit.events'), ('billing.usage_daily'), ('billing.usage_warnings'),
           ('tenancy.closings'), ('tenancy.erasures'), ('tenancy.retention_holds')
$$
"""

# Ordinary tables and the partitions that hold rows. `height`: the longest chain of foreign keys that ends in the
# table, so a table comes after everything that references it. 50 means that the keys form a circle.
TABLES = f"""
CREATE FUNCTION tenancy.tables_of_tenants()
RETURNS TABLE (relation regclass, table_name text, kept boolean, height integer)
LANGUAGE sql STABLE {SAFE}
AS $$
    WITH RECURSIVE found AS (
        SELECT c.oid, rn.nspname || '.' || r.relname AS table_name
        FROM pg_class c
        JOIN pg_namespace n ON n.oid = c.relnamespace
        JOIN pg_class r ON r.oid = coalesce(pg_partition_root(c.oid)::oid, c.oid)
        JOIN pg_namespace rn ON rn.oid = r.relnamespace
        WHERE c.relkind = 'r' AND n.nspname <> 'information_schema' AND n.nspname !~ '^pg_'
          AND EXISTS (SELECT 1 FROM pg_attribute a
                      WHERE a.attrelid = c.oid AND a.attname = 'tenant_id' AND NOT a.attisdropped)
    ), heights AS (
        SELECT f.oid, 0 AS height FROM found f
        UNION
        SELECT k.confrelid, h.height + 1 FROM heights h
        JOIN pg_constraint k ON k.contype = 'f' AND k.conrelid = h.oid AND k.confrelid <> h.oid
        WHERE h.height < 50
    )
    SELECT f.oid::regclass, f.table_name, f.table_name IN (SELECT tenancy.kept_after_erasure()), max(h.height)
    FROM found f JOIN heights h ON h.oid = f.oid GROUP BY f.oid, f.table_name
$$
"""  # noqa: S608

COUNT = f"""
CREATE FUNCTION tenancy.count_tenant_rows()
RETURNS TABLE (table_name text, kept boolean, row_count bigint)
LANGUAGE plpgsql STABLE SECURITY DEFINER {SAFE}
AS $$
DECLARE
    tenant uuid := {TENANT};
    each record;
BEGIN
    {BOUND}
    FOR each IN SELECT * FROM tenancy.tables_of_tenants() t ORDER BY t.table_name LOOP
        table_name := each.table_name;
        kept := each.kept;
        EXECUTE format('SELECT count(*) FROM %s t WHERE t.tenant_id = $1', each.relation) INTO row_count USING tenant;
        RETURN NEXT;
    END LOOP;
END
$$
"""  # noqa: S608

BEGIN = f"""
CREATE FUNCTION tenancy.begin_erasure(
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
END
$$
"""  # noqa: S608

CONTINUE = f"""
CREATE FUNCTION tenancy.continue_erasure(any_found boolean, caller_clock timestamptz) RETURNS void
LANGUAGE plpgsql SECURITY DEFINER {SAFE}
AS $$
DECLARE
    tenant uuid := {TENANT};
BEGIN
    {ERASING}
    IF any_found IS NOT false THEN  -- not `found`, which PL/pgSQL sets itself
        UPDATE tenancy.erasures e SET found_at = clock_timestamp(), erased_at = NULL WHERE e.tenant_id = tenant;
    END IF;
    -- A command that starts, or goes on after a stop, reads every table from its start.
    UPDATE tenancy.erasures e SET reached = NULL WHERE e.tenant_id = tenant AND e.reached IS NOT NULL;
END
$$
"""  # noqa: S608

# Each statement names the tenant, and forced row-level security shows no other. Sequential scans are off, so that a
# call reads the tenant's rows by an index and not everybody's: every such table has an index led by `tenant_id`
# (horizon.core.tenant_tables). That makes the planner's costs huge, which would have each statement compiled: JIT is
# off too.
#
# The next call goes on from the key that this one reached (`tenancy.erasures.reached`): from the start, it would read
# again every index entry of the rows deleted before, and the time would grow with the square of the rows. The place
# only saves time. A table is left once a read from its start finds nothing, and the look at the end reads them all.
#
# A row that another of the same table references is skipped, and goes in a later read from the start.
ERASE = f"""
CREATE FUNCTION tenancy.erase_rows(max_rows integer, caller_clock timestamptz)
RETURNS TABLE (table_name text, erased integer)
LANGUAGE plpgsql SECURITY DEFINER {SAFE} SET enable_seqscan = off SET jit = off
AS $$
DECLARE
    tenant uuid := {TENANT};
    each record;
    place jsonb;
    past jsonb;
    unreferenced text;
    key_columns text[];
    in_order text;
    further text;
    doomed tid[];
BEGIN
    {ERASING}
    IF max_rows IS NULL OR max_rows NOT BETWEEN 1 AND 10000 THEN
        RAISE EXCEPTION 'max_rows must be between 1 and 10000' USING ERRCODE = '22023';
    END IF;
    SELECT e.reached INTO place FROM tenancy.erasures e WHERE e.tenant_id = tenant;
    FOR each IN SELECT * FROM tenancy.tables_of_tenants() t WHERE NOT t.kept ORDER BY t.height, t.table_name, t.relation
    LOOP
        IF each.height >= 50 THEN
            RAISE EXCEPTION 'the foreign keys of % form a circle', each.table_name USING ERRCODE = '55000';
        END IF;
        IF place IS NOT NULL AND place ->> 'relation' <> each.relation::text THEN
            CONTINUE;  -- a table before the place: a read from its start found nothing
        END IF;
        past := place -> 'key';
        place := NULL;

        SELECT coalesce(string_agg(format(
            ' AND NOT EXISTS (SELECT 1 FROM %s r WHERE %s)', each.relation,
            (SELECT string_agg(format('r.%I = s.%I', c.attname, p.attname), ' AND ')
             FROM unnest(k.conkey, k.confkey) AS pair (child, parent)
             JOIN pg_attribute c ON c.attrelid = k.conrelid AND c.attnum = pair.child
             JOIN pg_attribute p ON p.attrelid = k.confrelid AND p.attnum = pair.parent)
        ), ''), '') INTO unreferenced
        FROM pg_constraint k WHERE k.contype = 'f' AND k.conrelid = each.relation AND k.confrelid = each.relation;
        SELECT array_agg(a.attname ORDER BY k.place) INTO key_columns
        FROM pg_constraint c, unnest(c.conkey) WITH ORDINALITY AS k (attnum, place)
        JOIN pg_attribute a ON a.attnum = k.attnum
        WHERE c.contype = 'p' AND c.conrelid = each.relation AND a.attrelid = c.conrelid;
        in_order := '';
        further := '';
        IF key_columns[1] = 'tenant_id' AND cardinality(key_columns) > 1 THEN
            key_columns := key_columns[2:];  -- compared too, the tenant would hide the place from the index
            SELECT ' ORDER BY ' || string_agg(format('s.%I', n), ', ' ORDER BY o),
                   format(' AND (%s) > (%s)', string_agg(format('s.%I', n), ', ' ORDER BY o),
                          string_agg(format('(jsonb_populate_record(NULL::%s, $3)).%I', each.relation, n), ', '
                                     ORDER BY o))
            INTO in_order, further FROM unnest(key_columns) WITH ORDINALITY AS k (n, o);
        END IF;

        LOOP
            EXECUTE format('SELECT ARRAY(SELECT s.ctid FROM %s s WHERE s.tenant_id = $1%s%s%s LIMIT $2)', each.relation,
                           unreferenced, CASE WHEN past IS NULL THEN '' ELSE further END, in_order)
                INTO doomed USING tenant, max_rows, past;
            EXIT WHEN cardinality(doomed) > 0 OR past IS NULL;
            past := NULL;  -- the end of the table: once more from its start
        END LOOP;
        IF cardinality(doomed) > 0 THEN
            IF in_order <> '' THEN
                EXECUTE format('SELECT to_jsonb(s) FROM %s s WHERE s.tenant_id = $1 AND s.ctid = $2', each.relation)
                    INTO past USING tenant, doomed[cardinality(doomed)];
                SELECT jsonb_object_agg(n, past -> n) INTO past FROM unnest(key_columns) AS k (n);
            END IF;
            EXECUTE format('DELETE FROM %s t WHERE t.tenant_id = $1 AND t.ctid = ANY ($2)', each.relation)
                USING tenant, doomed;
            GET DIAGNOSTICS erased = ROW_COUNT;
            UPDATE tenancy.erasures e
            SET found_at = clock_timestamp(), erased_at = NULL,
                reached = jsonb_build_object('relation', each.relation::text, 'key', past)
            WHERE e.tenant_id = tenant;
            table_name := each.table_name;
            RETURN NEXT;
            RETURN;
        END IF;
    END LOOP;
    UPDATE tenancy.erasures e SET reached = NULL WHERE e.tenant_id = tenant AND e.reached IS NOT NULL;
END
$$
"""  # noqa: S608

# The first table that has a row of the tenant, but the kept ones; null when none has.
LEFT_OVER = f"""
CREATE FUNCTION tenancy.table_left_over(tenant uuid) RETURNS text
LANGUAGE plpgsql STABLE {SAFE} SET enable_seqscan = off SET jit = off
AS $$
DECLARE
    each record;
    left_over boolean;
BEGIN
    FOR each IN SELECT * FROM tenancy.tables_of_tenants() t WHERE NOT t.kept ORDER BY t.table_name LOOP
        EXECUTE format('SELECT EXISTS (SELECT 1 FROM %s t WHERE t.tenant_id = $1)', each.relation)
            INTO left_over USING tenant;
        IF left_over THEN
            RETURN each.table_name;
        END IF;
    END LOOP;
    RETURN NULL;
END
$$
"""  # noqa: S608
NOTHING_LEFT = f"""
    left_over := tenancy.table_left_over(tenant);
    IF left_over IS NOT NULL THEN
        RAISE EXCEPTION '% still has rows of the tenant: run tenant-erase again', left_over {REFUSED};
    END IF;
"""

END_LOOK = f"""
CREATE FUNCTION tenancy.end_erasure_look(caller_clock timestamptz) RETURNS timestamptz
LANGUAGE plpgsql SECURITY DEFINER {SAFE}
AS $$
DECLARE
    tenant uuid := {TENANT};
    left_over text;
    since timestamptz;
BEGIN
    {ERASING}
    {NOTHING_LEFT}
    UPDATE tenancy.erasures e SET erased_at = coalesce(e.erased_at, clock_timestamp()) WHERE e.tenant_id = tenant
    RETURNING e.erased_at INTO since;
    RETURN since;
END
$$
"""  # noqa: S608

# A hold does not stop it: what it certifies is gone, and the kept rows only stay longer.
FACTS = f"""
CREATE FUNCTION tenancy.certificate_facts(caller_clock timestamptz) RETURNS jsonb
LANGUAGE plpgsql SECURITY DEFINER {SAFE}
AS $$
DECLARE
    tenant uuid := {TENANT};
    left_over text;
    record_of tenancy.erasures;
    addresses interval;
BEGIN
    {TIMED}
    {BEGUN}
    SELECT e.* INTO record_of FROM tenancy.erasures e WHERE e.tenant_id = tenant;
    IF record_of.erased_at IS NULL THEN
        RAISE EXCEPTION 'the erasure is not over: run tenant-erase again' {REFUSED};
    END IF;
    IF record_of.erased_at + interval '168 hours' > clock_timestamp() THEN
        RAISE EXCEPTION 'nothing is found only since % UTC: a certificate needs 7 days of it',
            to_char(record_of.erased_at, 'YYYY-MM-DD HH24:MI') {REFUSED};
    END IF;
    {NOTHING_LEFT}
    -- The migration that makes the audit log clear addresses and browsers makes this function, with the period.
    IF to_regprocedure('audit.address_retention()') IS NULL THEN
        RAISE EXCEPTION 'no rule clears the addresses and browsers of the audit log after 6 months yet (#498)'
            {REFUSED};
    END IF;
    EXECUTE 'SELECT audit.address_retention()' INTO addresses;
    IF addresses IS NULL OR addresses > interval '6 months' THEN
        RAISE EXCEPTION 'the audit log keeps addresses and browsers longer than 6 months (#498)' {REFUSED};
    END IF;
    RETURN jsonb_build_object(
        'kept', (SELECT jsonb_object_agg(r.table_name, r.total) FROM (
            SELECT c.table_name, sum(c.row_count) AS total FROM tenancy.count_tenant_rows() c WHERE c.kept
            GROUP BY c.table_name) r),
        'last_usage', (SELECT max(u.day) FROM billing.usage_daily u WHERE u.tenant_id = tenant),
        'addresses_until', (SELECT max(e.occurred_at) + addresses FROM audit.events e
                            WHERE e.tenant_id = tenant AND (e.ip IS NOT NULL OR e.user_agent IS NOT NULL)),
        'held_by', (SELECT h.reference FROM tenancy.retention_holds h WHERE h.tenant_id = tenant)
    );
END
$$
"""  # noqa: S608

CERTIFY = f"""
CREATE FUNCTION tenancy.certify_erasure(sha256 text, caller_clock timestamptz) RETURNS timestamptz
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
    INSERT INTO core.due_work (tenant_id, kind, item_id, due_at)
    VALUES (tenant, 'erased-records', 'records', date_trunc('month', at) + interval '1 month');
    RETURN at;
END
$$
"""  # noqa: S608

EXPIRE = f"""
CREATE FUNCTION tenancy.expire_erased(caller_clock timestamptz) RETURNS boolean
LANGUAGE plpgsql SECURITY DEFINER {SAFE}
AS $$
DECLARE
    tenant uuid := {TENANT};
BEGIN
    {TIMED}
    IF NOT EXISTS (SELECT 1 FROM tenancy.tenants t WHERE t.id = tenant AND t.status = 'erased') THEN
        RETURN false;
    END IF;
    PERFORM billing.expire_usage(caller_clock);  -- deletes nothing while the tenant is on hold
    IF EXISTS (SELECT 1 FROM tenancy.retention_holds h WHERE h.tenant_id = tenant)
       OR EXISTS (SELECT 1 FROM billing.usage_daily u WHERE u.tenant_id = tenant)
       OR EXISTS (SELECT 1 FROM billing.usage_warnings w WHERE w.tenant_id = tenant)
       OR EXISTS (SELECT 1 FROM audit.events e WHERE e.tenant_id = tenant)
       OR NOT EXISTS (SELECT 1 FROM tenancy.erasures e
                      WHERE e.tenant_id = tenant AND e.certified_at + interval '5 years' <= clock_timestamp()) THEN
        RETURN false;
    END IF;
    DELETE FROM tenancy.erasures e WHERE e.tenant_id = tenant;
    DELETE FROM tenancy.closings c WHERE c.tenant_id = tenant;
    DELETE FROM tenancy.tenants t WHERE t.id = tenant;  -- its row of core.due_work goes with it
    RETURN true;
END
$$
"""  # noqa: S608

KNOWN_USERS = f"""
CREATE FUNCTION tenancy.known_users() RETURNS SETOF uuid
LANGUAGE plpgsql STABLE SECURITY DEFINER {SAFE}
AS $$
DECLARE
    tenant uuid := {TENANT};
    an_id text := '^[0-9a-f]{{8}}(-[0-9a-f]{{4}}){{3}}-[0-9a-f]{{12}}$';
BEGIN
    {BOUND}
    RETURN QUERY
        SELECT e.actor_id::uuid FROM audit.events e
        WHERE e.tenant_id = tenant AND e.actor_type = 'user' AND e.actor_id ~ an_id
        UNION SELECT e.target_id::uuid FROM audit.events e
        WHERE e.tenant_id = tenant AND e.target_type = 'user' AND e.target_id ~ an_id
        UNION SELECT m.user_id::uuid FROM tenancy.members m WHERE m.tenant_id = tenant AND m.user_id::text ~ an_id;
END
$$
"""  # noqa: S608

HELPERS = ("tenancy.kept_after_erasure()", "tenancy.tables_of_tenants()", "tenancy.table_left_over(uuid)")
FUNCTIONS = {
    "tenancy.count_tenant_rows()": OFFBOARD,
    "tenancy.known_users()": OFFBOARD,
    "tenancy.begin_erasure(uuid, text, text, jsonb, timestamptz)": OFFBOARD,
    "tenancy.continue_erasure(boolean, timestamptz)": OFFBOARD,
    "tenancy.erase_rows(integer, timestamptz)": OFFBOARD,
    "tenancy.end_erasure_look(timestamptz)": OFFBOARD,
    "tenancy.certificate_facts(timestamptz)": OFFBOARD,
    "tenancy.certify_erasure(text, timestamptz)": OFFBOARD,
    "tenancy.expire_erased(timestamptz)": API,
}
POLICIES = {
    "delete_delivered ON core.outbox": "dispatched_at IS NOT NULL",
    "delete_expired ON platform.grant_runs": "expires_at < now()",
}
OR_THE_OWNER = f"OR current_user = '{OWNER}'"


def _statuses(*names: str) -> None:
    op.execute("ALTER TABLE tenancy.tenants DROP CONSTRAINT tenants_status")
    listed = ", ".join(f"'{name}'" for name in names)
    op.execute(f"ALTER TABLE tenancy.tenants ADD CONSTRAINT tenants_status CHECK (status IN ({listed}))")


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    _statuses("active", "suspended", "closing", "erasing", "erased")
    op.execute(
        """
        CREATE TABLE tenancy.erasures (
            tenant_id uuid PRIMARY KEY REFERENCES tenancy.tenants (id),
            closing_id uuid NOT NULL,
            begun_at timestamptz NOT NULL,
            held jsonb NOT NULL,          -- how much each store held when it began: numbers by table or prefix
            found_at timestamptz NOT NULL CHECK (found_at >= begun_at),  -- when something was last found and erased
            erased_at timestamptz CHECK (erased_at >= found_at),         -- since when a look finds nothing
            reached jsonb,                -- where the deletion of rows goes on: a table, and the last key deleted
            certified_at timestamptz CHECK (certified_at >= erased_at + interval '168 hours'),
            certificate_sha256 text CHECK (certificate_sha256 ~ '^[0-9a-f]{64}$'),
            CHECK ((certified_at IS NULL) = (certificate_sha256 IS NULL)),
            FOREIGN KEY (tenant_id, closing_id) REFERENCES tenancy.closings (tenant_id, id)
        )
        """
    )
    for statement in tenant_isolation_statements("erasures", schema="tenancy"):
        op.execute(statement)
    op.execute(f"GRANT SELECT ON tenancy.erasures TO {OFFBOARD}")
    for policy, condition in POLICIES.items():
        op.execute(f"ALTER POLICY {policy} USING ({condition} {OR_THE_OWNER})")
    for function in (
        KEPT,
        TABLES,
        LEFT_OVER,
        COUNT,
        KNOWN_USERS,
        BEGIN,
        CONTINUE,
        ERASE,
        END_LOOK,
        FACTS,
        CERTIFY,
        EXPIRE,
    ):
        op.execute(function)
    for signature in (*HELPERS, *FUNCTIONS):
        op.execute(f"REVOKE ALL ON FUNCTION {signature} FROM PUBLIC")
    for signature, role in FUNCTIONS.items():
        op.execute(f"GRANT EXECUTE ON FUNCTION {signature} TO {role}")


def downgrade() -> None:
    # An erasure that began cannot be undone, and without its record it could not be finished.
    op.execute("ALTER TABLE tenancy.erasures NO FORCE ROW LEVEL SECURITY")
    op.execute(
        "DO $$ BEGIN IF EXISTS (SELECT 1 FROM tenancy.erasures) THEN "
        "RAISE EXCEPTION 'the erasure of a tenant has begun: its record would be lost'; END IF; END $$"
    )
    for signature in (*reversed(list(FUNCTIONS)), *reversed(HELPERS)):
        op.execute(f"DROP FUNCTION {signature}")
    for policy, condition in POLICIES.items():
        op.execute(f"ALTER POLICY {policy} USING ({condition})")
    op.execute("DROP TABLE tenancy.erasures")
    _statuses("active", "suspended", "closing")
