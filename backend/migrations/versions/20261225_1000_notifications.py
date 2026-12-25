"""notifications: what users are told, their mail and their preferences (issue #115).

- `notifications.notices` has a row per thing a user is told. The worker that dispatches the outbox writes it, the API
  shows it to its user and marks it read, and the notifications worker deletes it after its retention.
- `notifications.deliveries` is the log of the notice's mail: the attempts, the last error's code and how it ended. It
  holds no address. It goes with its notice.
- `notifications.preferences` has a row for each kind of notice the user chose for.
- A new notice makes its tenant's `notification-mail` row of `core.due_work` due, as a new event does for the outbox:
  the trigger writes it, so the worker needs no grant on that table.

A run keeps the user who asked for it and a schedule the one who last saved it, both null for what was there before.
`worker_rt` reads the address, the state and the language of a member, and the language a user chose.

All are tenant tables under forced RLS.

Revision ID: 8d1f6b3a9c47
Revises: 5b8e2d6f0a94
Create Date: 2026-12-25 10:00:00
"""

from collections.abc import Sequence

from alembic import op

from horizon.core.tenant_tables import tenant_isolation_statements

revision: str = "8d1f6b3a9c47"
down_revision: str | Sequence[str] | None = "5b8e2d6f0a94"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

KIND = "text NOT NULL CHECK (kind IN ('run_completed', 'run_failed'))"
MEMBER = "SELECT (tenant_id, user_id, email, locale, state) ON tenancy.members"
LOCALE = "SELECT (tenant_id, user_id, locale) ON identity.user_preferences"

DUE = """
CREATE FUNCTION notifications.mail_due() RETURNS trigger
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog, pg_temp
AS $$
BEGIN
    INSERT INTO core.due_work (tenant_id, kind, item_id, due_at)
    SELECT DISTINCT i.tenant_id, 'notification-mail', 'mail', now() FROM inserted i
    ON CONFLICT (tenant_id, kind, item_id)
    DO UPDATE SET due_at = EXCLUDED.due_at, leased_until = NULL;
    RETURN NULL;
END
$$
"""


def upgrade() -> None:
    op.execute("ALTER TABLE forecasting.runs ADD COLUMN requested_by text CHECK (requested_by <> '')")
    op.execute("ALTER TABLE forecasting.run_schedules ADD COLUMN saved_by text CHECK (saved_by <> '')")

    op.execute("CREATE SCHEMA notifications")
    op.execute("GRANT USAGE ON SCHEMA notifications TO api_rt, worker_rt")
    op.execute(
        f"""
        CREATE TABLE notifications.notices (
            tenant_id uuid NOT NULL REFERENCES tenancy.tenants (id),
            id uuid NOT NULL,
            user_id text NOT NULL CHECK (user_id <> ''),
            kind {KIND},
            run_id uuid NOT NULL,
            scope text NOT NULL CHECK (scope ~ '^[a-z][a-z0-9_-]{{0,63}}$'),
            in_app boolean NOT NULL,
            created_at timestamptz NOT NULL DEFAULT now(),
            read_at timestamptz,
            PRIMARY KEY (tenant_id, id)
        )
        """
    )
    # A user's list, the newest first (ids are ordered by time), and the count of what they have not read.
    op.execute("CREATE INDEX notices_of_user ON notifications.notices (tenant_id, user_id, id) WHERE in_app")
    op.execute(
        "CREATE INDEX notices_unread ON notifications.notices (tenant_id, user_id, id) WHERE in_app AND read_at IS NULL"
    )
    op.execute("CREATE INDEX notices_age ON notifications.notices (tenant_id, created_at)")
    op.execute(
        """
        CREATE TABLE notifications.deliveries (
            tenant_id uuid NOT NULL,
            notice_id uuid NOT NULL,
            status text NOT NULL DEFAULT 'pending' CHECK (status IN ('pending', 'sent', 'failed', 'skipped')),
            attempts smallint NOT NULL DEFAULT 0 CHECK (attempts >= 0),
            next_attempt_at timestamptz NOT NULL DEFAULT now(),
            error_code text CHECK (error_code ~ '^[a-z][a-z0-9_]{0,63}$'),
            finished_at timestamptz,
            PRIMARY KEY (tenant_id, notice_id),
            FOREIGN KEY (tenant_id, notice_id) REFERENCES notifications.notices (tenant_id, id) ON DELETE CASCADE,
            CHECK ((status = 'pending') = (finished_at IS NULL)),
            CHECK (status NOT IN ('failed', 'skipped') OR error_code IS NOT NULL)
        )
        """
    )
    op.execute(
        "CREATE INDEX deliveries_due ON notifications.deliveries (tenant_id, next_attempt_at, notice_id) "
        "WHERE status = 'pending'"
    )
    op.execute(
        f"""
        CREATE TABLE notifications.preferences (
            tenant_id uuid NOT NULL REFERENCES tenancy.tenants (id),
            user_id text NOT NULL CHECK (user_id <> ''),
            kind {KIND},
            in_app boolean NOT NULL,
            mail boolean NOT NULL,
            updated_at timestamptz NOT NULL DEFAULT now(),
            PRIMARY KEY (tenant_id, user_id, kind)
        )
        """
    )
    for table in ("notices", "deliveries", "preferences"):
        for statement in tenant_isolation_statements(table, schema="notifications"):
            op.execute(statement)

    op.execute(DUE)
    op.execute("REVOKE ALL ON FUNCTION notifications.mail_due() FROM PUBLIC")
    op.execute(
        "CREATE TRIGGER mail_due AFTER INSERT ON notifications.notices "
        "REFERENCING NEW TABLE AS inserted FOR EACH STATEMENT EXECUTE FUNCTION notifications.mail_due()"
    )

    op.execute("GRANT SELECT, UPDATE (read_at) ON notifications.notices TO api_rt")
    op.execute("GRANT SELECT ON notifications.deliveries TO api_rt")  # the scheduler asks when mail is due
    op.execute("GRANT SELECT, INSERT, UPDATE (in_app, mail, updated_at) ON notifications.preferences TO api_rt")
    op.execute("GRANT SELECT, INSERT, DELETE ON notifications.notices TO worker_rt")
    op.execute(
        "GRANT SELECT, INSERT, UPDATE (status, attempts, next_attempt_at, error_code, finished_at) "
        "ON notifications.deliveries TO worker_rt"
    )
    op.execute("GRANT SELECT ON notifications.preferences TO worker_rt")
    op.execute("GRANT USAGE ON SCHEMA identity TO worker_rt")
    op.execute(f"GRANT {MEMBER} TO worker_rt")
    op.execute(f"GRANT {LOCALE} TO worker_rt")


def downgrade() -> None:
    op.execute(f"REVOKE {LOCALE} FROM worker_rt")
    op.execute(f"REVOKE {MEMBER} FROM worker_rt")
    op.execute("REVOKE USAGE ON SCHEMA identity FROM worker_rt")
    for table in ("deliveries", "preferences", "notices"):
        op.execute(f"DROP TABLE notifications.{table}")
    op.execute("DROP FUNCTION notifications.mail_due()")
    op.execute("DROP SCHEMA notifications")  # fails, rather than drop it too, if anything else is in the schema
    op.execute("DELETE FROM core.due_work WHERE kind = 'notification-mail'")
    op.execute("ALTER TABLE forecasting.run_schedules DROP COLUMN saved_by")
    op.execute("ALTER TABLE forecasting.runs DROP COLUMN requested_by")
