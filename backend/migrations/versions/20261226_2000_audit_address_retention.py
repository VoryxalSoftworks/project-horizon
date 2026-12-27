"""audit: the address and the browser of an event go 6 months after it (issue #498, ADR-0029).

- `audit.events` gets three columns:
  - `address_salt`, 32 random bytes of an event that has an address or a browser;
  - `address_proof`, a SHA-256 over the salt, the address and the browser;
  - `hash_format`: 2, and 1 for the events there were before. A locked digest may hold a hash of theirs from which an
    address could be guessed, but for the request and trace ids, which are random: those two go with the address, and
    the proof covers them.
- A trigger makes the salt and the proof of each event that is inserted, whatever the statement gives. A constraint
  keeps an address from being there without a salt.

A downgrade is refused once an address was cleared: without the proof nothing would tell that from tampering. The days
sealed since this migration cannot be checked by the code from before it.

Revision ID: b5f1d2c7a983
Revises: 9d3b6c1e8f47
Create Date: 2026-12-26 20:00:00
"""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op

revision: str = "b5f1d2c7a983"
down_revision: str | Sequence[str] | None = "9d3b6c1e8f47"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

SAFE = "SET search_path = pg_catalog, pg_temp SET timezone = 'UTC'"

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


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.execute(f"ALTER TABLE audit.events {', '.join(COLUMNS)}")
    for function in (FIELD, PROOF, PROVE):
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
    for signature in (
        "audit.hash_field(bytea)",
        "audit.address_proof(smallint, bytea, inet, text, text, text)",
        "audit.prove_address()",
    ):
        op.execute(f"REVOKE ALL ON FUNCTION {signature} FROM PUBLIC")


def downgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.execute("ALTER TABLE audit.events NO FORCE ROW LEVEL SECURITY")
    op.execute(
        "DO $$ BEGIN IF EXISTS (SELECT 1 FROM audit.events WHERE address_proof IS NOT NULL AND address_salt IS NULL) "
        "THEN RAISE EXCEPTION 'addresses were cleared: without the proofs, that would look like tampering'; "
        "END IF; END $$"
    )
    op.execute("ALTER TABLE audit.events FORCE ROW LEVEL SECURITY")
    op.execute("DROP TRIGGER prove_address ON audit.events")
    for name in CONSTRAINTS:
        op.execute(f"ALTER TABLE audit.events DROP CONSTRAINT {name}")
    for signature in (
        "audit.prove_address()",
        "audit.address_proof(smallint, bytea, inet, text, text, text)",
        "audit.hash_field(bytea)",
    ):
        op.execute(f"DROP FUNCTION {signature}")
    op.execute("ALTER TABLE audit.events DROP COLUMN address_salt, DROP COLUMN address_proof, DROP COLUMN hash_format")
