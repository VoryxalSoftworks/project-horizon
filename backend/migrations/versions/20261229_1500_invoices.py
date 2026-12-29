"""billing: monthly invoices from the plan and the metered usage (issue #572, pricing-and-packaging §7).

- `billing.terms`: what was agreed with a tenant: the first month to invoice, the days to pay and negotiated prices, in
  centavos. An operator records it (`admin set-billing-terms`, as the API's role). A tenant without a row is never
  invoiced.
- `billing.plan_changes`: every plan and limits a tenant has had. A trigger on `billing.subscriptions` adds a row in the
  transaction of the change, whoever makes it, the version of the code before this one included. It runs with the rights
  of who made the change, so the roles that write a subscription may insert here. Append-only: only the erasure of the
  tenant deletes it. A tenant that has a plan gets its first row here, with the time its plan began.
- `billing.invoices`: one per tenant and month. `needs_review` has a reason and no total, and may still become `issued`;
  an issued one never changes. Only the worker writes them.
- `billing.invoice_lines`: what an issued invoice is made of. At the end of a transaction the lines of an invoice add up
  to its total, or the transaction fails, so none can be added to an issued one later.
- `billing.expire_usage` deletes invoices too, 5 years after the month they were due in (Código Civil, art. 206, §5, I:
  a claim for payment expires 5 years after it is due). It returns how many went, in a third column.
- Invoices and their lines stay after the tenant's erasure, as the usage records do, and `tenancy.expire_erased` waits
  for them. `tenancy.certificate_facts` says when the last one was due.

Revision ID: d4f8a1c36b72
Revises: 5c1d8f3a9e60
Create Date: 2026-12-29 15:00:00
"""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op

from horizon.core.db_roles import API, CONSOLE, WORKER
from horizon.core.tenant_tables import tenant_isolation_statements

revision: str = "d4f8a1c36b72"
down_revision: str | Sequence[str] | None = "5c1d8f3a9e60"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

TENANT = "NULLIF(current_setting('app.tenant_id', true), '')::uuid"
SAFE = "SET search_path = pg_catalog, pg_temp SET timezone = 'UTC'"
REFUSED = "USING ERRCODE = 'TE001'"

PLANS = "'essencial', 'profissional', 'enterprise'"
KEPT = ("audit.events", "billing.usage_daily", "billing.usage_warnings")
KEPT += ("tenancy.closings", "tenancy.erasures", "tenancy.retention_holds", "core.due_work")

TABLES = {
    "terms": f"""
        CREATE TABLE billing.terms (
            tenant_id uuid PRIMARY KEY,
            first_month date NOT NULL CHECK (extract(day FROM first_month) = 1),
            last_month date CHECK (extract(day FROM last_month) = 1 AND last_month >= first_month),
            payment_days smallint NOT NULL CHECK (payment_days BETWEEN 1 AND 90),
            negotiated_plan text CHECK (negotiated_plan IN ({PLANS})),
            monthly_fee bigint CHECK (monthly_fee >= 0),
            extra_block bigint CHECK (extra_block >= 0),
            extra_seat bigint CHECK (extra_seat >= 0),
            updated_at timestamptz NOT NULL DEFAULT now(),
            CHECK ((negotiated_plan IS NULL) = (monthly_fee IS NULL AND extra_block IS NULL))
        )
    """,
    "plan_changes": """
        CREATE TABLE billing.plan_changes (
            tenant_id uuid NOT NULL,
            changed_at timestamptz NOT NULL,
            plan text NOT NULL,
            active_series_limit integer,
            planner_seats_limit integer,
            PRIMARY KEY (tenant_id, changed_at)
        )
    """,
    "invoices": """
        CREATE TABLE billing.invoices (
            tenant_id uuid NOT NULL,
            id uuid NOT NULL,
            month date NOT NULL CHECK (extract(day FROM month) = 1),
            status text NOT NULL CHECK (status IN ('issued', 'needs_review')),
            review_reason text,
            plan text,
            series_peak bigint CHECK (series_peak >= 0),
            series_limit bigint,
            seats_limit bigint,
            currency text NOT NULL DEFAULT 'BRL' CHECK (currency = 'BRL'),
            total bigint CHECK (total >= 0),
            issued_at timestamptz,
            due_on date,
            created_at timestamptz NOT NULL DEFAULT now(),
            PRIMARY KEY (tenant_id, id),
            UNIQUE (tenant_id, month),
            CHECK (CASE status WHEN 'issued'
                   THEN review_reason IS NULL AND num_nulls(plan, series_peak, total, issued_at, due_on) = 0
                   ELSE review_reason IS NOT NULL AND num_nonnulls(total, issued_at, due_on) = 0 END)
        )
    """,
    "invoice_lines": """
        CREATE TABLE billing.invoice_lines (
            tenant_id uuid NOT NULL,
            invoice_id uuid NOT NULL,
            position smallint NOT NULL,
            kind text NOT NULL CHECK (kind IN ('plan_fee', 'extra_series', 'extra_seats')),
            plan text NOT NULL,
            first_day date NOT NULL,
            last_day date NOT NULL CHECK (last_day >= first_day),
            quantity integer NOT NULL CHECK (quantity > 0),
            unit_price bigint NOT NULL CHECK (unit_price >= 0),
            amount bigint NOT NULL CHECK (amount > 0),
            PRIMARY KEY (tenant_id, invoice_id, position),
            FOREIGN KEY (tenant_id, invoice_id) REFERENCES billing.invoices (tenant_id, id) ON DELETE CASCADE
        )
    """,
}

KEEP_HISTORY = """
CREATE FUNCTION billing.keep_plan_change() RETURNS trigger LANGUAGE plpgsql SET search_path = pg_catalog, pg_temp AS $$
BEGIN
    IF TG_OP = 'UPDATE' AND (NEW.plan, NEW.active_series_limit, NEW.planner_seats_limit)
                            IS NOT DISTINCT FROM (OLD.plan, OLD.active_series_limit, OLD.planner_seats_limit) THEN
        RETURN NULL;
    END IF;
    INSERT INTO billing.plan_changes (tenant_id, changed_at, plan, active_series_limit, planner_seats_limit)
    VALUES (NEW.tenant_id, clock_timestamp(), NEW.plan, NEW.active_series_limit, NEW.planner_seats_limit);
    RETURN NULL;
END
$$
"""

# The bound tenant must be the row's: under row-level security nothing of another one is seen.
REFUSE_HISTORY = f"""
CREATE FUNCTION billing.refuse_history_change() RETURNS trigger LANGUAGE plpgsql {SAFE} AS $$
BEGIN
    IF TG_OP = 'DELETE' AND TG_LEVEL = 'ROW' THEN
        IF OLD.tenant_id = {TENANT}
           AND EXISTS (SELECT 1 FROM tenancy.tenants t WHERE t.id = OLD.tenant_id AND t.status = 'erasing') THEN
            RETURN OLD;
        END IF;
    END IF;
    RAISE EXCEPTION 'billing.% is append-only', TG_TABLE_NAME USING ERRCODE = 'insufficient_privilege';
END
$$
"""  # noqa: S608

REFUSE_INVOICES = f"""
CREATE FUNCTION billing.refuse_invoice_change() RETURNS trigger LANGUAGE plpgsql {SAFE} AS $$
BEGIN
    IF TG_LEVEL = 'ROW' AND TG_OP = 'UPDATE' THEN
        IF OLD.status = 'needs_review' AND (NEW.tenant_id, NEW.id, NEW.month) = (OLD.tenant_id, OLD.id, OLD.month) THEN
            RETURN NEW;
        END IF;
    ELSIF TG_LEVEL = 'ROW' THEN
        IF coalesce(OLD.due_on, OLD.month) < date_trunc('month', now() - interval '5 years')::date
           AND OLD.tenant_id = {TENANT} AND current_setting('transaction_isolation') = 'read committed'
           AND NOT EXISTS (SELECT 1 FROM tenancy.retention_holds h WHERE h.tenant_id = OLD.tenant_id) THEN
            RETURN OLD;
        END IF;
    END IF;
    RAISE EXCEPTION 'an invoice does not change once it is issued' USING ERRCODE = 'insufficient_privilege';
END
$$
"""  # noqa: S608

REFUSE_LINES = f"""
CREATE FUNCTION billing.refuse_line_change() RETURNS trigger LANGUAGE plpgsql {SAFE} AS $$
BEGIN
    IF TG_OP = 'DELETE' AND TG_LEVEL = 'ROW' THEN
        IF OLD.tenant_id = {TENANT}  -- it goes with its invoice, by the foreign key
           AND NOT EXISTS (SELECT 1 FROM billing.invoices i WHERE i.tenant_id = OLD.tenant_id AND i.id = OLD.invoice_id)
        THEN
            RETURN OLD;
        END IF;
    END IF;
    RAISE EXCEPTION 'billing.% is append-only', TG_TABLE_NAME USING ERRCODE = 'insufficient_privilege';
END
$$
"""  # noqa: S608

LINES_ADD_UP = """
CREATE FUNCTION billing.lines_add_up() RETURNS trigger LANGUAGE plpgsql SET search_path = pg_catalog, pg_temp AS $$
DECLARE
    invoice uuid;
BEGIN
    IF TG_TABLE_NAME = 'invoices' THEN
        invoice := NEW.id;
    ELSE
        invoice := NEW.invoice_id;
    END IF;
    IF EXISTS (
        SELECT 1 FROM billing.invoices i WHERE i.tenant_id = NEW.tenant_id AND i.id = invoice
        AND coalesce(i.total, 0) <> (SELECT coalesce(sum(l.amount), 0) FROM billing.invoice_lines l
                                     WHERE l.tenant_id = i.tenant_id AND l.invoice_id = i.id)
    ) THEN
        RAISE EXCEPTION 'the lines of an invoice add up to its total' USING ERRCODE = 'check_violation';
    END IF;
    RETURN NULL;
END
$$
"""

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


def expire_usage(column: str = "", start: str = "", delete: str = "") -> str:
    """The function of e2b7f4a91c60, word for word but for what is given."""
    return f"""
CREATE FUNCTION billing.expire_usage(caller_clock timestamptz)
RETURNS TABLE (days integer, warnings integer{column})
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
    warnings := 0;{start}
    IF NOT EXISTS (SELECT 1 FROM tenancy.retention_holds h WHERE h.tenant_id = tenant) THEN{delete}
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


# One a month, so there are never many. Their lines go with them.
DELETE_INVOICES = """
        DELETE FROM billing.invoices i WHERE i.tenant_id = tenant AND coalesce(i.due_on, i.month) < past;
        GET DIAGNOSTICS invoices = ROW_COUNT;"""

# From here to `expire_erased`: the functions of 9d3b6c1e8f47 that change here, word for word but for their parameter.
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
BEGUN = f"""
    IF NOT EXISTS (SELECT 1 FROM tenancy.tenants t WHERE t.id = tenant AND t.status = 'erasing') THEN
        RAISE EXCEPTION 'the erasure of this tenant has not begun, or is over' {REFUSED};
    END IF;
"""  # noqa: S608
NOTHING_LEFT = f"""
    left_over := tenancy.table_left_over(tenant);
    IF left_over IS NOT NULL THEN
        RAISE EXCEPTION '% still has rows of the tenant: run tenant-erase again', left_over {REFUSED};
    END IF;
"""


def certificate_facts(fact: str) -> str:
    return f"""
CREATE OR REPLACE FUNCTION tenancy.certificate_facts(caller_clock timestamptz) RETURNS jsonb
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
        'last_usage', (SELECT max(u.day) FROM billing.usage_daily u WHERE u.tenant_id = tenant),{fact}
        'addresses_until', (SELECT max(e.occurred_at) + addresses FROM audit.events e
                            WHERE e.tenant_id = tenant AND (e.ip IS NOT NULL OR e.user_agent IS NOT NULL)),
        'held_by', (SELECT h.reference FROM tenancy.retention_holds h WHERE h.tenant_id = tenant)
    );
END
$$
"""  # noqa: S608


LAST_INVOICE = """
        'last_invoice', (SELECT max(coalesce(i.due_on, i.month)) FROM billing.invoices i WHERE i.tenant_id = tenant),"""


def expire_erased(condition: str) -> str:
    return f"""
CREATE OR REPLACE FUNCTION tenancy.expire_erased(caller_clock timestamptz) RETURNS boolean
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
       OR EXISTS (SELECT 1 FROM billing.usage_warnings w WHERE w.tenant_id = tenant){condition}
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


NO_INVOICE = """
       OR EXISTS (SELECT 1 FROM billing.invoices i WHERE i.tenant_id = tenant)"""


def _kept_after_erasure(*tables: str) -> str:
    rows = ", ".join(f"('{table}')" for table in tables)
    head = "CREATE OR REPLACE FUNCTION tenancy.kept_after_erasure() RETURNS SETOF text LANGUAGE sql IMMUTABLE AS $$"
    return f"{head} VALUES {rows} $$"


def _replace_expire_usage(function: str) -> None:
    op.execute("DROP FUNCTION billing.expire_usage(timestamptz)")  # its columns change
    op.execute(function)
    op.execute("REVOKE ALL ON FUNCTION billing.expire_usage(timestamptz) FROM PUBLIC")
    op.execute(f"GRANT EXECUTE ON FUNCTION billing.expire_usage(timestamptz) TO {WORKER}")


def _append_only(table: str, function: str) -> None:
    op.execute(
        f"CREATE TRIGGER {table}_append_only BEFORE UPDATE OR DELETE ON billing.{table} "
        f"FOR EACH ROW EXECUTE FUNCTION billing.{function}()"
    )
    op.execute(
        f"CREATE TRIGGER {table}_no_truncate BEFORE TRUNCATE ON billing.{table} "
        f"FOR EACH STATEMENT EXECUTE FUNCTION billing.{function}()"
    )


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    for table, create in TABLES.items():
        op.execute(create)
        for statement in tenant_isolation_statements(table, schema="billing"):
            op.execute(statement)

    op.execute(f"GRANT SELECT, INSERT, UPDATE ON billing.terms TO {API}")
    op.execute(f"GRANT SELECT ON billing.terms, billing.plan_changes TO {WORKER}")
    op.execute(f"GRANT INSERT ON billing.plan_changes TO {API}, {CONSOLE}")
    op.execute(f"GRANT SELECT ON billing.invoices, billing.invoice_lines TO {API}, {WORKER}")
    op.execute(f"GRANT INSERT ON billing.invoices, billing.invoice_lines TO {WORKER}")
    op.execute(
        "GRANT UPDATE (status, review_reason, plan, series_peak, series_limit, seats_limit, total, issued_at, due_on) "
        f"ON billing.invoices TO {WORKER}"
    )

    for function in (KEEP_HISTORY, REFUSE_HISTORY, REFUSE_INVOICES, REFUSE_LINES, LINES_ADD_UP):
        op.execute(function)
    op.execute(
        "CREATE TRIGGER subscriptions_history AFTER INSERT OR UPDATE ON billing.subscriptions "
        "FOR EACH ROW EXECUTE FUNCTION billing.keep_plan_change()"
    )
    _append_only("plan_changes", "refuse_history_change")
    _append_only("invoices", "refuse_invoice_change")
    _append_only("invoice_lines", "refuse_line_change")
    for table in ("invoices", "invoice_lines"):
        op.execute(
            f"CREATE CONSTRAINT TRIGGER {table}_add_up AFTER INSERT OR UPDATE ON billing.{table} "
            "DEFERRABLE INITIALLY DEFERRED FOR EACH ROW EXECUTE FUNCTION billing.lines_add_up()"
        )

    # The owner sees every tenant's subscription only while row-level security is not forced on it.
    op.execute("ALTER TABLE billing.subscriptions NO FORCE ROW LEVEL SECURITY")
    op.execute("ALTER TABLE billing.plan_changes NO FORCE ROW LEVEL SECURITY")
    op.execute(
        "INSERT INTO billing.plan_changes (tenant_id, changed_at, plan, active_series_limit, planner_seats_limit) "
        "SELECT tenant_id, since, plan, active_series_limit, planner_seats_limit FROM billing.subscriptions"
    )
    # `since` is the last change of plan. What came before was not kept: say so, and a month of then is not guessed.
    op.execute(
        "INSERT INTO billing.plan_changes (tenant_id, changed_at, plan) "
        "SELECT tenant_id, timestamptz '2000-01-01 00:00+00', 'unknown' FROM billing.subscriptions"
    )
    op.execute("ALTER TABLE billing.plan_changes FORCE ROW LEVEL SECURITY")
    op.execute("ALTER TABLE billing.subscriptions FORCE ROW LEVEL SECURITY")

    _replace_expire_usage(expire_usage(", invoices integer", "\n    invoices := 0;", DELETE_INVOICES))
    op.execute(_kept_after_erasure(*KEPT, "billing.invoices", "billing.invoice_lines"))
    op.execute(certificate_facts(LAST_INVOICE))
    op.execute(expire_erased(NO_INVOICE))


def downgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.execute("ALTER TABLE billing.invoices NO FORCE ROW LEVEL SECURITY")
    op.execute(
        "DO $$ BEGIN IF EXISTS (SELECT 1 FROM billing.invoices WHERE status = 'issued') THEN "
        "RAISE EXCEPTION 'invoices were issued: a downgrade would lose them'; END IF; END $$"
    )
    op.execute(expire_erased(""))
    op.execute(certificate_facts(""))
    op.execute(_kept_after_erasure(*KEPT))
    _replace_expire_usage(expire_usage())
    op.execute("DROP TRIGGER subscriptions_history ON billing.subscriptions")
    for table in reversed(TABLES):
        op.execute(f"DROP TABLE billing.{table}")
    for name in (
        "keep_plan_change",
        "refuse_history_change",
        "refuse_invoice_change",
        "refuse_line_change",
        "lines_add_up",
    ):
        op.execute(f"DROP FUNCTION billing.{name}()")
