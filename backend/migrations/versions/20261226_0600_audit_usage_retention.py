"""Retention of the audit log and of usage records (issue #464, 02-data-platform §6).

- `audit.drop_expired_month(caller_clock)` drops the oldest month of the log once it ended 5 years ago, as a whole
  partition: no event is ever deleted by a statement of its own, and no role gains a `DELETE`.
  - Only `audit_rt` may execute it. It takes no month and no date, and says what it did: `dropped`, `none` (nothing is
    due), `held` (a tenant is on hold), `waiting` (a month went less than 20 hours ago) or `busy` (another pass runs, or
    the log could not be locked within 2 seconds). Only the first changes anything.
  - A partition holds every tenant's events, so one hold keeps every month. Row-level security hides the holds of other
    tenants from the function; `audit.month_holds` has a row per hold, with a random mark and no tenant, which triggers
    keep.
  - `audit.dropped_months` lists what went, for people. The integrity check does not read it.
- `audit.event_months()` lists the partitions and their bounds.
- The months of the log go on to December 2036. The partition of November 2031 had no end: it would have held every
  later event, and never have been dropped.
- `billing.expire_usage(caller_clock)` deletes the bound tenant's usage records and warnings of the months that ended 5
  years ago, at most 12 months a call. Only `worker_rt` may execute it. The tables' trigger, which binds the owner too,
  lets a row go only when its month ended 5 years ago and its tenant is not on hold.

Both functions work like those of #463: `SECURITY DEFINER`, refused without a bound tenant, for an owner that row-level
security would not bind, and for a caller whose clock is more than a day away from the database's. They also refuse a
transaction that is not read committed: it might not see a hold made since it began.

Revision ID: e2b7f4a91c60
Revises: 4c7e2a9d5b13
Create Date: 2026-12-26 06:00:00
"""

from __future__ import annotations

from collections.abc import Iterator, Sequence

from alembic import op

from horizon.core.tenant_tables import tenant_isolation_statements

revision: str = "e2b7f4a91c60"
down_revision: str | Sequence[str] | None = "4c7e2a9d5b13"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

TENANT = "NULLIF(current_setting('app.tenant_id', true), '')::uuid"
SAFE = "SET search_path = pg_catalog, pg_temp SET timezone = 'UTC'"
MONTHS_LOCK = "hashtextextended('audit.months', 0)"  # a drop, and whoever makes a hold

OPEN_END = "events_2031_11"  # the last partition of 4e9b6d20c7a5
LAST = (2036, 12)

GUARDS = """
    IF tenant IS NULL THEN
        RAISE EXCEPTION 'no tenant is bound' USING ERRCODE = '42501';
    END IF;
    -- RLS binds the owner only while it is neither a superuser nor BYPASSRLS: refuse to run otherwise.
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = current_user AND (rolsuper OR rolbypassrls)) THEN
        RAISE EXCEPTION 'the owner of this function must be bound by row-level security' USING ERRCODE = '42501';
    END IF;
    IF caller_clock IS NULL OR caller_clock NOT BETWEEN now() - interval '1 day' AND now() + interval '1 day' THEN
        RAISE EXCEPTION 'the clocks of the caller and the database differ: nothing is deleted'
            USING ERRCODE = '22023';
    END IF;
    -- Any other level reads as of the transaction's start, and would not see a hold made since.
    IF current_setting('transaction_isolation') <> 'read committed' THEN
        RAISE EXCEPTION 'the transaction must be read committed' USING ERRCODE = '25001';
    END IF;
"""

# A bound is null where the partition has none (MINVALUE, MAXVALUE).
EVENT_MONTHS = f"""
CREATE FUNCTION audit.event_months()
RETURNS TABLE (partition_name name, from_at timestamptz, until_at timestamptz)
LANGUAGE sql STABLE {SAFE}
AS $$
    SELECT c.relname, substring(b.bound FROM $re$FROM \\('([^']+)'\\)$re$)::timestamptz,
           substring(b.bound FROM $re$TO \\('([^']+)'\\)$re$)::timestamptz
    FROM pg_class p
    JOIN pg_namespace n ON n.oid = p.relnamespace
    JOIN pg_inherits i ON i.inhparent = p.oid
    JOIN pg_class c ON c.oid = i.inhrelid
    CROSS JOIN LATERAL (SELECT pg_get_expr(c.relpartbound, c.oid) AS bound) b
    WHERE n.nspname = 'audit' AND p.relname = 'events'
$$
"""  # noqa: S608

DROP_MONTH = f"""
CREATE FUNCTION audit.drop_expired_month(caller_clock timestamptz)
RETURNS TABLE (outcome text, month date)
LANGUAGE plpgsql SECURITY DEFINER {SAFE} SET lock_timeout = '2s'
AS $$
DECLARE
    tenant uuid := {TENANT};
    doomed name;
    ended timestamptz;
BEGIN
    {GUARDS}
    IF NOT EXISTS (SELECT 1 FROM audit.event_months() m WHERE m.until_at + interval '5 years' <= now()) THEN
        RETURN QUERY SELECT 'none', NULL::date;
        RETURN;
    END IF;
    IF NOT pg_try_advisory_xact_lock({MONTHS_LOCK}) THEN
        RETURN QUERY SELECT 'busy', NULL::date;
        RETURN;
    END IF;
    -- Asked again under the lock: another pass may have dropped it meanwhile.
    SELECT m.partition_name, m.until_at INTO doomed, ended
    FROM audit.event_months() m WHERE m.until_at + interval '5 years' <= now() ORDER BY m.until_at LIMIT 1;
    IF doomed IS NULL THEN
        RETURN QUERY SELECT 'none', NULL::date;
        RETURN;
    END IF;
    IF EXISTS (SELECT 1 FROM audit.month_holds) THEN
        RETURN QUERY SELECT 'held', NULL::date;
        RETURN;
    END IF;
    IF EXISTS (SELECT 1 FROM audit.dropped_months d WHERE d.dropped_at > now() - interval '20 hours') THEN
        RETURN QUERY SELECT 'waiting', NULL::date;
        RETURN;
    END IF;
    BEGIN
        EXECUTE format('DROP TABLE audit.%I', doomed);
    EXCEPTION WHEN lock_not_available THEN
        RETURN QUERY SELECT 'busy', NULL::date;
        RETURN;
    END;
    INSERT INTO audit.dropped_months (month) VALUES ((ended - interval '1 month')::date);
    RETURN QUERY SELECT 'dropped', (ended - interval '1 month')::date;
END
$$
"""  # noqa: S608

HOLD_MONTHS = f"""
CREATE FUNCTION tenancy.retention_hold_keeps_months() RETURNS trigger LANGUAGE plpgsql SECURITY DEFINER
SET search_path = pg_catalog, pg_temp AS $$
BEGIN
    IF TG_OP = 'INSERT' THEN
        PERFORM pg_advisory_xact_lock({MONTHS_LOCK});  -- a drop that runs ends first
        INSERT INTO audit.month_holds (mark) VALUES (NEW.mark);
    ELSE
        DELETE FROM audit.month_holds h WHERE h.mark = OLD.mark;
    END IF;
    RETURN NULL;
END
$$
"""  # noqa: S608

EXPIRE_USAGE = f"""
CREATE FUNCTION billing.expire_usage(caller_clock timestamptz)
RETURNS TABLE (days integer, warnings integer)
LANGUAGE plpgsql SECURITY DEFINER {SAFE}
AS $$
DECLARE
    tenant uuid := {TENANT};
    past date := date_trunc('month', now() - interval '5 years')::date;  -- the months before it ended 5 years ago
    oldest date;
BEGIN
    {GUARDS}
    -- The lock that making a hold takes too (tenancy.retention_hold_waits).
    PERFORM pg_advisory_xact_lock(hashtextextended('forecasting.run_pins:' || tenant::text, 0));
    days := 0;
    warnings := 0;
    IF NOT EXISTS (SELECT 1 FROM tenancy.retention_holds h WHERE h.tenant_id = tenant) THEN
        SELECT least(
            (SELECT min(u.day) FROM billing.usage_daily u WHERE u.tenant_id = tenant),
            (SELECT min(w.month) FROM billing.usage_warnings w WHERE w.tenant_id = tenant)
        ) INTO oldest;
        past := least(past, (date_trunc('month', oldest) + interval '12 months')::date);
        DELETE FROM billing.usage_daily u WHERE u.tenant_id = tenant AND u.day < past;
        GET DIAGNOSTICS days = ROW_COUNT;
        DELETE FROM billing.usage_warnings w WHERE w.tenant_id = tenant AND w.month < past;
        GET DIAGNOSTICS warnings = ROW_COUNT;
    END IF;
    RETURN NEXT;
END
$$
"""  # noqa: S608

# The bound tenant must be the row's: under row-level security a hold of another one is not seen.
REFUSE_CHANGE = f"""
CREATE OR REPLACE FUNCTION billing.refuse_change() RETURNS trigger LANGUAGE plpgsql {SAFE} AS $$
DECLARE
    month date;
BEGIN
    IF TG_OP = 'DELETE' AND TG_LEVEL = 'ROW' THEN
        IF TG_TABLE_NAME = 'usage_daily' THEN
            month := date_trunc('month', OLD.day)::date;
        ELSE
            month := OLD.month;
        END IF;
        IF month < date_trunc('month', now() - interval '5 years')::date AND OLD.tenant_id = {TENANT}
           AND current_setting('transaction_isolation') = 'read committed'
           AND NOT EXISTS (SELECT 1 FROM tenancy.retention_holds h WHERE h.tenant_id = OLD.tenant_id) THEN
            RETURN OLD;
        END IF;
    END IF;
    RAISE EXCEPTION 'billing.% is append-only', TG_TABLE_NAME USING ERRCODE = 'insufficient_privilege';
END
$$
"""  # noqa: S608
REFUSE_CHANGE_BEFORE = """
CREATE OR REPLACE FUNCTION billing.refuse_change() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    RAISE EXCEPTION 'billing.% is append-only', TG_TABLE_NAME USING ERRCODE = 'insufficient_privilege';
END
$$
"""

FUNCTIONS = {
    "audit.event_months()": "audit_rt",
    "audit.drop_expired_month(timestamptz)": "audit_rt",
    "billing.expire_usage(timestamptz)": "worker_rt",
}


def months_ahead() -> Iterator[tuple[str, str, str]]:
    """The partitions after `OPEN_END`: name and bounds. The last one has no end."""
    year, month = 2031, 12
    while (year, month) <= LAST:
        after = (year + month // 12, month % 12 + 1)
        end = "MAXVALUE" if (year, month) == LAST else f"'{after[0]}-{after[1]:02d}-01 00:00:00+00'"
        yield f"events_{year}_{month:02d}", f"'{year}-{month:02d}-01 00:00:00+00'", end
        year, month = after


def reattach(end: str) -> None:
    op.execute(f"ALTER TABLE audit.events DETACH PARTITION audit.{OPEN_END}")
    op.execute(
        f"ALTER TABLE audit.events ATTACH PARTITION audit.{OPEN_END} "
        f"FOR VALUES FROM ('2031-11-01 00:00:00+00') TO ({end})"
    )


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    reattach("'2031-12-01 00:00:00+00'")
    for name, start, end in months_ahead():
        op.execute(f"CREATE TABLE audit.{name} PARTITION OF audit.events FOR VALUES FROM ({start}) TO ({end})")
        for statement in tenant_isolation_statements(name, schema="audit"):
            op.execute(statement)

    op.execute(
        "CREATE TABLE audit.dropped_months (month date PRIMARY KEY, dropped_at timestamptz NOT NULL DEFAULT now())"
    )
    op.execute("CREATE TABLE audit.month_holds (mark uuid PRIMARY KEY, held_at timestamptz NOT NULL DEFAULT now())")
    op.execute("ALTER TABLE tenancy.retention_holds ADD COLUMN mark uuid NOT NULL DEFAULT gen_random_uuid()")
    # The owner sees every tenant's holds only while row-level security is not forced on it.
    op.execute("ALTER TABLE tenancy.retention_holds NO FORCE ROW LEVEL SECURITY")
    op.execute("INSERT INTO audit.month_holds (mark, held_at) SELECT mark, held_at FROM tenancy.retention_holds")
    op.execute("ALTER TABLE tenancy.retention_holds FORCE ROW LEVEL SECURITY")

    for function in (EVENT_MONTHS, DROP_MONTH, HOLD_MONTHS, EXPIRE_USAGE, REFUSE_CHANGE):
        op.execute(function)
    op.execute("REVOKE ALL ON FUNCTION tenancy.retention_hold_keeps_months() FROM PUBLIC")
    op.execute(
        "CREATE TRIGGER retention_hold_keeps_months AFTER INSERT OR DELETE ON tenancy.retention_holds "
        "FOR EACH ROW EXECUTE FUNCTION tenancy.retention_hold_keeps_months()"
    )
    for signature, role in FUNCTIONS.items():
        op.execute(f"REVOKE ALL ON FUNCTION {signature} FROM PUBLIC")
        op.execute(f"GRANT EXECUTE ON FUNCTION {signature} TO {role}")


def downgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    # What was dropped cannot come back, and an event of a month that goes here would be lost.
    op.execute("ALTER TABLE audit.events NO FORCE ROW LEVEL SECURITY")
    op.execute(
        "DO $$ BEGIN IF EXISTS (SELECT 1 FROM audit.dropped_months) "
        "OR EXISTS (SELECT 1 FROM audit.events WHERE occurred_at >= '2031-12-01 00:00:00+00') THEN "
        "RAISE EXCEPTION 'the audit log has months that a downgrade would lose'; END IF; END $$"
    )
    op.execute("ALTER TABLE audit.events FORCE ROW LEVEL SECURITY")
    op.execute("DROP TRIGGER retention_hold_keeps_months ON tenancy.retention_holds")
    op.execute("DROP FUNCTION tenancy.retention_hold_keeps_months()")
    op.execute(REFUSE_CHANGE_BEFORE)
    for signature in ("billing.expire_usage(timestamptz)", "audit.drop_expired_month(timestamptz)"):
        op.execute(f"DROP FUNCTION {signature}")
    op.execute("DROP FUNCTION audit.event_months()")
    op.execute("ALTER TABLE tenancy.retention_holds DROP COLUMN mark")
    op.execute("DROP TABLE audit.month_holds")
    op.execute("DROP TABLE audit.dropped_months")
    for name, _, _ in months_ahead():
        op.execute(f"DROP TABLE audit.{name}")
    reattach("MAXVALUE")
