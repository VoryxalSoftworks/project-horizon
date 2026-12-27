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

from horizon.core.db_roles import AUDITOR

revision: str = "b5f1d2c7a983"
down_revision: str | Sequence[str] | None = "9d3b6c1e8f47"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

TENANT = "NULLIF(current_setting('app.tenant_id', true), '')::uuid"
SAFE = "SET search_path = pg_catalog, pg_temp SET timezone = 'UTC'"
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


def _vacuum(settings: str) -> str:
    return f"""
        DO $$ DECLARE month name; BEGIN
            FOR month IN SELECT partition_name FROM audit.event_months() LOOP
                EXECUTE format('ALTER TABLE audit.%I {settings}', month);
            END LOOP;
        END $$
    """  # noqa: S608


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


def downgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.execute("ALTER TABLE audit.events NO FORCE ROW LEVEL SECURITY")
    op.execute(
        "DO $$ BEGIN IF EXISTS (SELECT 1 FROM audit.events WHERE address_proof IS NOT NULL AND address_salt IS NULL) "
        "THEN RAISE EXCEPTION 'addresses were cleared: without the proofs, that would look like tampering'; "
        "END IF; END $$"
    )
    op.execute("ALTER TABLE audit.events FORCE ROW LEVEL SECURITY")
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
