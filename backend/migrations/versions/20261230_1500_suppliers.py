"""suppliers, supplier_portal: people of a supplier read the forecasts that were sent to them (issue #145, ADR-0036).

- `suppliers.suppliers`, `suppliers.people`: whom a tenant shares with, and who may come in for them. A person has an
  account in the realm `horizon-suppliers`, never one of the tenant's organization. A trigger writes every time with
  the database's clock and allows each step once; only `supplier_portal.accept` writes that a person accepted.
- `suppliers.directory`: which tenants a person has, two ids and nothing else. It is the second tenant table read across
  tenants, by one more policy: the owner's functions see the rows of the person that the transaction names. A trigger
  of `people` writes it, and no role does.
- `suppliers.shares`, `share_items`: what a supplier gets. `copies`, `copy_lines`: the numbers of a published plan as
  they were sent; they never change, and only one of a share in use is sent. `copy_openings`: who opened one.
- The schema `supplier_portal` is all that `supplier_rt` reaches: five functions, and no table or view. They answer only
  while `suppliers.reading` holds: the person that the transaction names has accepted an access of its tenant that has
  not ended, for a supplier that is in use. Functions and not views, because a view's plan is the caller's: `EXPLAIN
  ANALYZE` counts the rows that a condition of the caller meets before the door is asked.
- `audit.events` accepts the actor type `supplier_user`.

Revision ID: 7b2e9f4c6a18
Revises: 5f1c8e3a9d27
Create Date: 2026-12-30 15:00:00
"""

from collections.abc import Sequence

from alembic import op

from horizon.core.tenant_tables import tenant_isolation_statements

revision: str = "7b2e9f4c6a18"
down_revision: str | Sequence[str] | None = "5f1c8e3a9d27"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

TENANT = "NULLIF(current_setting('app.tenant_id', true), '')::uuid"
PERSON = "NULLIF(current_setting('app.supplier_person', true), '')"
SAFE = "SET search_path = pg_catalog, pg_temp SET timezone = 'UTC'"
REFUSED = "USING ERRCODE = 'check_violation'"
ACTORS = ("user", "system", "operator", "agent", "api_key", "platform_admin")

TABLES = {
    "suppliers": """
        CREATE TABLE suppliers.suppliers (
            tenant_id uuid NOT NULL REFERENCES tenancy.tenants (id),
            id uuid NOT NULL,
            code text COLLATE "C" NOT NULL CHECK (char_length(code) BETWEEN 1 AND 64),
            name text NOT NULL CHECK (char_length(name) BETWEEN 1 AND 200),
            created_by text NOT NULL CHECK (created_by <> ''),
            created_at timestamptz NOT NULL DEFAULT now(),
            ended_by text CHECK (ended_by <> ''),
            ended_at timestamptz,
            PRIMARY KEY (tenant_id, id),
            CHECK ((ended_at IS NULL) = (ended_by IS NULL))
        )
    """,
    # No state: who has no `person_id` is being invited, who has no `accepted_at` has not answered. An access that ended
    # by its time has no `ended_by`.
    "people": """
        CREATE TABLE suppliers.people (
            tenant_id uuid NOT NULL,
            id uuid NOT NULL,
            supplier_id uuid NOT NULL,
            email text CHECK (char_length(email) BETWEEN 3 AND 254 AND email = lower(email)),
            locale text NOT NULL CHECK (locale IN ('pt-BR', 'en', 'es-419')),
            person_id text CHECK (char_length(person_id) BETWEEN 1 AND 255),
            invited_by text NOT NULL CHECK (invited_by <> ''),
            invited_at timestamptz NOT NULL,
            answer_by timestamptz NOT NULL,
            mailed_at timestamptz,
            accepted_at timestamptz,
            renewed_at timestamptz,
            ends_at timestamptz NOT NULL,
            ended_by text CHECK (ended_by <> ''),
            ended_at timestamptz,
            error_code text CHECK (error_code ~ '^[a-z][a-z0-9_]{0,63}$'),
            tried_at timestamptz,               -- a step that did not work: the others go first, and it goes later
            PRIMARY KEY (tenant_id, id),
            FOREIGN KEY (tenant_id, supplier_id) REFERENCES suppliers.suppliers (tenant_id, id),
            CHECK (ended_at IS NOT NULL OR email IS NOT NULL),
            CHECK (person_id IS NOT NULL OR num_nonnulls(mailed_at, accepted_at) = 0),
            CHECK (ended_at IS NOT NULL OR ended_by IS NULL),
            CONSTRAINT people_a_year CHECK (ends_at <= coalesce(renewed_at, invited_at) + interval '12 months')
        )
    """,
    "directory": """
        CREATE TABLE suppliers.directory (
            tenant_id uuid NOT NULL,
            person_id text NOT NULL,
            PRIMARY KEY (tenant_id, person_id)
        )
    """,
    "shares": """
        CREATE TABLE suppliers.shares (
            tenant_id uuid NOT NULL,
            id uuid NOT NULL,
            supplier_id uuid NOT NULL,
            name text NOT NULL CHECK (char_length(name) BETWEEN 1 AND 200),
            scope text NOT NULL CHECK (char_length(scope) BETWEEN 1 AND 64),
            by_location boolean NOT NULL,
            locations text[] CHECK (cardinality(locations) BETWEEN 1 AND 200),
            periods smallint NOT NULL CHECK (periods BETWEEN 1 AND 52),
            revision integer NOT NULL DEFAULT 1 CHECK (revision >= 1),
            lines integer NOT NULL CHECK (lines BETWEEN 1 AND 5000),
            created_by text NOT NULL CHECK (created_by <> ''),
            created_at timestamptz NOT NULL DEFAULT now(),
            changed_by text CHECK (changed_by <> ''),
            changed_at timestamptz,
            ended_by text CHECK (ended_by <> ''),
            ended_at timestamptz,
            PRIMARY KEY (tenant_id, id),
            UNIQUE (tenant_id, id, supplier_id),
            FOREIGN KEY (tenant_id, supplier_id) REFERENCES suppliers.suppliers (tenant_id, id),
            CHECK (NOT by_location OR locations IS NOT NULL),
            CHECK ((changed_at IS NULL) = (changed_by IS NULL)),
            CHECK ((ended_at IS NULL) = (ended_by IS NULL))
        )
    """,
    "share_items": """
        CREATE TABLE suppliers.share_items (
            tenant_id uuid NOT NULL,
            share_id uuid NOT NULL,
            item_code text COLLATE "C" NOT NULL CHECK (char_length(item_code) BETWEEN 1 AND 64),
            own_code text CHECK (char_length(own_code) BETWEEN 1 AND 64),
            PRIMARY KEY (tenant_id, share_id, item_code),
            FOREIGN KEY (tenant_id, share_id) REFERENCES suppliers.shares (tenant_id, id)
        )
    """,
    # What the share said is copied too: the share can change, and what was sent cannot.
    "copies": """
        CREATE TABLE suppliers.copies (
            tenant_id uuid NOT NULL,
            id uuid NOT NULL,
            share_id uuid NOT NULL,
            supplier_id uuid NOT NULL,
            share_revision integer NOT NULL,
            name text NOT NULL,
            by_location boolean NOT NULL,
            plan_version_id uuid NOT NULL,      -- no reference: the copy stays when retention deletes its plan
            plan_published_at timestamptz NOT NULL,
            edits_seq integer NOT NULL CHECK (edits_seq >= 0),
            status text NOT NULL DEFAULT 'preparing'
                CHECK (status IN ('preparing', 'ready', 'failed', 'open', 'replaced', 'withdrawn')),
            error_code text CHECK (error_code ~ '^[a-z][a-z0-9_]{0,63}$'),
            starts date[],                      -- the first day of each period, and the day after the last one
            lines integer CHECK (lines >= 0),
            missing text[],                     -- items of the share that the plan does not have
            missing_locations text[],           -- and locations, for these items
            requested_by text NOT NULL CHECK (requested_by <> ''),
            requested_at timestamptz NOT NULL DEFAULT now(),
            sent_by text CHECK (sent_by <> ''),
            sent_at timestamptz,
            closed_by text CHECK (closed_by <> ''),
            closed_at timestamptz,
            lines_deleted_at timestamptz,
            tried_at timestamptz,               -- when a worker last began to prepare it
            PRIMARY KEY (tenant_id, id),
            FOREIGN KEY (tenant_id, share_id, supplier_id) REFERENCES suppliers.shares (tenant_id, id, supplier_id),
            CHECK ((status = 'failed') = (error_code IS NOT NULL)),
            CHECK ((sent_at IS NULL) = (sent_by IS NULL)),
            CHECK (status <> 'open' OR sent_at IS NOT NULL),
            CHECK ((status IN ('failed', 'replaced', 'withdrawn')) = (closed_at IS NOT NULL)),
            CHECK (status NOT IN ('ready', 'open') OR num_nulls(starts, lines, missing, missing_locations) = 0)
        )
    """,
    "copy_lines": """
        CREATE TABLE suppliers.copy_lines (
            tenant_id uuid NOT NULL,
            copy_id uuid NOT NULL,
            place integer NOT NULL CHECK (place >= 1),
            item_code text NOT NULL,
            own_code text,
            description text,
            unit text,
            location_code text,
            location_name text,
            quantities double precision[] NOT NULL,
            PRIMARY KEY (tenant_id, copy_id, place),
            FOREIGN KEY (tenant_id, copy_id) REFERENCES suppliers.copies (tenant_id, id)
        )
    """,
    "copy_openings": """
        CREATE TABLE suppliers.copy_openings (
            tenant_id uuid NOT NULL,
            copy_id uuid NOT NULL,
            person uuid NOT NULL,               -- the row of `people`
            opened_at timestamptz NOT NULL,
            PRIMARY KEY (tenant_id, copy_id, person),
            FOREIGN KEY (tenant_id, copy_id) REFERENCES suppliers.copies (tenant_id, id),
            FOREIGN KEY (tenant_id, person) REFERENCES suppliers.people (tenant_id, id)
        )
    """,
}

INDEXES = (
    "CREATE UNIQUE INDEX suppliers_code ON suppliers.suppliers (tenant_id, lower(code)) WHERE ended_at IS NULL",
    # One access of an address, and of an account, at a time: the door finds one supplier or none.
    "CREATE UNIQUE INDEX people_email ON suppliers.people (tenant_id, email) WHERE ended_at IS NULL",
    "CREATE UNIQUE INDEX people_person ON suppliers.people (tenant_id, person_id) WHERE ended_at IS NULL",
    "CREATE INDEX people_of_supplier ON suppliers.people (tenant_id, supplier_id, id)",
    "CREATE INDEX people_accounts ON suppliers.people (tenant_id, person_id)",
    "CREATE INDEX directory_person ON suppliers.directory (person_id, tenant_id)",
    "CREATE INDEX shares_of_supplier ON suppliers.shares (tenant_id, supplier_id, id)",
    # At most one copy that the supplier reads, and one on its way.
    "CREATE UNIQUE INDEX copies_open ON suppliers.copies (tenant_id, share_id) WHERE status = 'open'",
    "CREATE UNIQUE INDEX copies_coming ON suppliers.copies (tenant_id, share_id) "
    "WHERE status IN ('preparing', 'ready')",
    "CREATE INDEX copies_newest ON suppliers.copies (tenant_id, share_id, id)",
    "CREATE INDEX copies_of_supplier ON suppliers.copies (tenant_id, supplier_id, sent_at, id) WHERE status = 'open'",
    "CREATE INDEX copies_preparing ON suppliers.copies (tenant_id, id) WHERE status = 'preparing'",
    "CREATE INDEX copies_closed ON suppliers.copies (tenant_id, closed_at) "
    "WHERE closed_at IS NOT NULL AND lines_deleted_at IS NULL",
)

# Runs as the role that writes. No role writes a time: they are the database's, and an access that ended stays so.
PEOPLE_STEPS = f"""
CREATE FUNCTION suppliers.people_steps() RETURNS trigger LANGUAGE plpgsql {SAFE} AS $$
DECLARE
    clock timestamptz := clock_timestamp();
BEGIN
    IF TG_OP = 'INSERT' THEN
        NEW.invited_at := clock;
        NEW.answer_by := clock + interval '3 days';
        NEW.ends_at := clock + interval '12 months';
        NEW.person_id := NULL;
        NEW.mailed_at := NULL;
        NEW.accepted_at := NULL;
        NEW.renewed_at := NULL;
        NEW.ended_by := NULL;
        NEW.ended_at := NULL;
        RETURN NEW;
    END IF;
    IF (NEW.tenant_id, NEW.id, NEW.supplier_id, NEW.locale, NEW.invited_by, NEW.invited_at, NEW.answer_by)
       IS DISTINCT FROM
       (OLD.tenant_id, OLD.id, OLD.supplier_id, OLD.locale, OLD.invited_by, OLD.invited_at, OLD.answer_by) THEN
        RAISE EXCEPTION 'an invitation does not change' {REFUSED};
    END IF;
    -- Otherwise an invitation could be sent to somebody else. A person whose account has another address now is
    -- corrected by the operator's command, whose role no running process has (ADR-0027).
    IF NEW.email IS DISTINCT FROM OLD.email AND NOT (
        (NEW.email IS NULL AND NEW.ended_at IS NOT NULL)
        OR (current_user = 'subject_rt' AND OLD.email IS NOT NULL AND OLD.person_id IS NOT NULL)
    ) THEN
        RAISE EXCEPTION 'an address is only forgotten, and once the access has ended' {REFUSED};
    END IF;
    IF OLD.person_id IS NOT NULL AND NEW.person_id IS DISTINCT FROM OLD.person_id THEN
        RAISE EXCEPTION 'an access stays with its account' {REFUSED};
    END IF;
    IF OLD.accepted_at IS NOT NULL AND NEW.accepted_at IS DISTINCT FROM OLD.accepted_at THEN
        RAISE EXCEPTION 'an access is accepted once' {REFUSED};
    END IF;
    IF OLD.ended_at IS NOT NULL AND (NEW.person_id, NEW.mailed_at, NEW.accepted_at, NEW.renewed_at, NEW.ends_at,
        NEW.ended_by, NEW.ended_at) IS DISTINCT FROM (OLD.person_id, OLD.mailed_at, OLD.accepted_at, OLD.renewed_at,
        OLD.ends_at, OLD.ended_by, OLD.ended_at) THEN
        RAISE EXCEPTION 'the access has ended' {REFUSED};
    END IF;
    IF NEW.ended_at IS NOT NULL AND OLD.ended_at IS NULL THEN
        NEW.ended_at := clock;
    END IF;
    IF NEW.mailed_at IS DISTINCT FROM OLD.mailed_at THEN
        NEW.mailed_at := clock;
    END IF;
    IF NEW.tried_at IS NOT NULL AND NEW.tried_at IS DISTINCT FROM OLD.tried_at THEN
        NEW.tried_at := clock;
    END IF;
    IF NEW.renewed_at IS DISTINCT FROM OLD.renewed_at THEN
        NEW.renewed_at := clock;
        NEW.ends_at := clock + interval '12 months';
    ELSE
        NEW.ends_at := OLD.ends_at;
    END IF;
    RETURN NEW;
END
$$
"""

# Of a supplier and of a share: each ends once, at the database's time.
ENDS_ONCE = f"""
CREATE FUNCTION suppliers.ends_once() RETURNS trigger LANGUAGE plpgsql {SAFE} AS $$
BEGIN
    IF OLD.ended_at IS NOT NULL THEN
        RAISE EXCEPTION 'it has ended' {REFUSED};
    END IF;
    IF NEW.ended_at IS NOT NULL THEN
        NEW.ended_at := clock_timestamp();
    END IF;
    RETURN NEW;
END
$$
"""

# Runs as the owner, bound to the row's tenant, which row-level security has accepted by then.
PEOPLE_FOLLOW = f"""
CREATE FUNCTION suppliers.people_follow() RETURNS trigger LANGUAGE plpgsql SECURITY DEFINER {SAFE} AS $$
BEGIN
    IF NEW.person_id IS NOT NULL AND NEW.ended_at IS NULL THEN
        INSERT INTO suppliers.directory (tenant_id, person_id) VALUES (NEW.tenant_id, NEW.person_id)
        ON CONFLICT DO NOTHING;
    ELSIF NEW.person_id IS NOT NULL AND (TG_OP = 'INSERT' OR OLD.ended_at IS NULL) THEN
        DELETE FROM suppliers.directory d WHERE d.tenant_id = NEW.tenant_id AND d.person_id = NEW.person_id;
    END IF;
    -- The scheduler looks at once, and says itself when to look again.
    INSERT INTO core.due_work (tenant_id, kind, item_id, due_at)
    VALUES (NEW.tenant_id, 'supplier-access', 'all', clock_timestamp())
    ON CONFLICT (tenant_id, kind, item_id) DO UPDATE SET due_at = EXCLUDED.due_at, leased_until = NULL;
    RETURN NULL;
END
$$
"""  # noqa: S608 - module constants only

# A copy goes one way, and what it says is final once it is ready.
COPY_STEPS = f"""
CREATE FUNCTION suppliers.copy_steps() RETURNS trigger LANGUAGE plpgsql {SAFE} AS $$
DECLARE
    clock timestamptz := clock_timestamp();
BEGIN
    IF (NEW.tenant_id, NEW.id, NEW.share_id, NEW.supplier_id, NEW.share_revision, NEW.name, NEW.by_location,
        NEW.plan_version_id, NEW.plan_published_at, NEW.edits_seq, NEW.requested_by, NEW.requested_at)
       IS DISTINCT FROM
       (OLD.tenant_id, OLD.id, OLD.share_id, OLD.supplier_id, OLD.share_revision, OLD.name, OLD.by_location,
        OLD.plan_version_id, OLD.plan_published_at, OLD.edits_seq, OLD.requested_by, OLD.requested_at)
       OR (OLD.status <> 'preparing'
           AND (NEW.starts, NEW.lines, NEW.missing, NEW.missing_locations)
               IS DISTINCT FROM (OLD.starts, OLD.lines, OLD.missing, OLD.missing_locations)) THEN
        RAISE EXCEPTION 'what a copy says does not change' {REFUSED};
    END IF;
    IF NEW.status = OLD.status THEN
        IF (NEW.sent_by, NEW.sent_at, NEW.closed_by, NEW.closed_at, NEW.error_code)
           IS DISTINCT FROM (OLD.sent_by, OLD.sent_at, OLD.closed_by, OLD.closed_at, OLD.error_code) THEN
            RAISE EXCEPTION 'a copy changes with its state' {REFUSED};
        END IF;
        RETURN NEW;
    END IF;
    IF (OLD.status, NEW.status) NOT IN (
        ('preparing', 'ready'), ('preparing', 'failed'), ('preparing', 'replaced'), ('preparing', 'withdrawn'),
        ('ready', 'open'), ('ready', 'replaced'), ('ready', 'withdrawn'),
        ('open', 'replaced'), ('open', 'withdrawn')
    ) THEN
        RAISE EXCEPTION 'a copy does not go from % to %', OLD.status, NEW.status {REFUSED};
    END IF;
    -- This has the row by now, so a lost writer is done: what it left has to be what the copy says.
    IF NEW.status = 'ready' AND NEW.lines IS DISTINCT FROM (
        SELECT count(*) FROM suppliers.copy_lines l WHERE l.tenant_id = NEW.tenant_id AND l.copy_id = NEW.id
    ) THEN
        RAISE EXCEPTION 'a copy has all its lines when it is ready' {REFUSED};
    END IF;
    IF NEW.status = 'open' THEN
        -- The locks make an end that is being written wait, or make this wait for it and see it. A transaction that
        -- changes a share or a supplier too changes it before its copies, and holds the tenant's lock (`tables`):
        -- without that lock, a send and an end could wait for each other.
        PERFORM 1 FROM suppliers.suppliers s WHERE s.tenant_id = NEW.tenant_id AND s.id = NEW.supplier_id
            AND s.ended_at IS NULL FOR SHARE;
        IF NOT FOUND THEN
            RAISE EXCEPTION 'the supplier has ended' {REFUSED};
        END IF;
        PERFORM 1 FROM suppliers.shares s WHERE s.tenant_id = NEW.tenant_id AND s.id = NEW.share_id
            AND s.ended_at IS NULL FOR SHARE;
        IF NOT FOUND THEN
            RAISE EXCEPTION 'the share has ended' {REFUSED};
        END IF;
    END IF;
    NEW.sent_at := CASE NEW.status WHEN 'open' THEN clock ELSE OLD.sent_at END;
    NEW.sent_by := CASE NEW.status WHEN 'open' THEN NEW.sent_by ELSE OLD.sent_by END;
    NEW.closed_at := CASE WHEN NEW.status IN ('failed', 'replaced', 'withdrawn') THEN clock END;
    RETURN NEW;
END
$$
"""  # noqa: S608 - module constants only
COPY_FOLLOW = f"""
CREATE FUNCTION suppliers.copy_follow() RETURNS trigger LANGUAGE plpgsql SECURITY DEFINER {SAFE} AS $$
BEGIN
    IF TG_OP = 'INSERT' OR NEW.status IS DISTINCT FROM OLD.status THEN
        INSERT INTO core.due_work (tenant_id, kind, item_id, due_at)
        VALUES (NEW.tenant_id, 'supplier-copies', 'all', clock_timestamp())
        ON CONFLICT (tenant_id, kind, item_id) DO UPDATE SET due_at = EXCLUDED.due_at, leased_until = NULL;
    END IF;
    RETURN NULL;
END
$$
"""  # noqa: S608 - module constants only

# The lines of a copy are written while it is prepared, by whoever holds its row: a writer that was given up for lost
# and goes on makes `ready` wait, or finds that the copy is past it. The policies below read the state without a lock.
LINE_STEPS = f"""
CREATE FUNCTION suppliers.copy_line_steps() RETURNS trigger LANGUAGE plpgsql {SAFE} AS $$
DECLARE
    touched record;
    state record;
BEGIN
    IF current_user <> 'worker_rt' THEN  -- no other role may write lines, but for the owner, who erases a tenant
        RETURN NULL;
    END IF;
    FOR touched IN SELECT DISTINCT r.tenant_id, r.copy_id FROM changed r LOOP
        SELECT c.status, c.closed_at INTO state FROM suppliers.copies c
        WHERE c.tenant_id = touched.tenant_id AND c.id = touched.copy_id FOR SHARE;
        IF (state.status = 'preparing' OR (TG_OP = 'DELETE' AND state.closed_at < now() - interval '90 days'))
           IS NOT TRUE THEN
            RAISE EXCEPTION 'the lines of a copy are final once it is ready' {REFUSED};
        END IF;
    END LOOP;
    RETURN NULL;
END
$$
"""  # noqa: S608 - module constants only

# The door: the access of the person that the transaction names, or NULL. `VOLATILE`, so that it reads what is committed
# now, also inside a cursor that was opened before.
ACCESS = "CREATE TYPE suppliers.access AS (tenant_id uuid, supplier_id uuid, person uuid)"
BOUND = "EXISTS (SELECT 1 FROM pg_roles WHERE rolname = current_user AND (rolsuper OR rolbypassrls))"
READING = f"""
CREATE FUNCTION suppliers.reading() RETURNS suppliers.access
LANGUAGE plpgsql VOLATILE SECURITY DEFINER {SAFE} AS $$
DECLARE
    tenant uuid := {TENANT};
    who text := {PERSON};
    clock timestamptz := clock_timestamp();
    found suppliers.access;
BEGIN
    -- `read committed`: any other level would go on seeing an access that the tenant has ended meanwhile.
    -- RLS binds the owner only while it is neither a superuser nor BYPASSRLS: show nothing otherwise.
    IF tenant IS NULL OR who IS NULL OR current_setting('transaction_isolation') <> 'read committed' OR {BOUND} THEN
        RETURN NULL;
    END IF;
    SELECT p.tenant_id, p.supplier_id, p.id INTO found FROM suppliers.people p
    JOIN suppliers.suppliers s ON s.tenant_id = p.tenant_id AND s.id = p.supplier_id
    JOIN tenancy.tenants t ON t.id = p.tenant_id
    WHERE p.tenant_id = tenant AND p.person_id = who AND p.accepted_at IS NOT NULL AND p.ended_at IS NULL
      AND p.ends_at > clock AND s.ended_at IS NULL AND t.status = 'active';
    RETURN found;
END
$$
"""  # noqa: S608 - module constants only

# The customers of the person that the transaction names, invitations that wait included. It binds each in turn, and
# then what was bound before.
CUSTOMERS = f"""
CREATE FUNCTION supplier_portal.customers()
RETURNS TABLE (tenant_id uuid, customer text, supplier text, accepted boolean, answer_by timestamptz,
               ends_at timestamptz)
LANGUAGE plpgsql VOLATILE SECURITY DEFINER {SAFE} AS $$
#variable_conflict use_column
DECLARE
    who text := {PERSON};
    before text := current_setting('app.tenant_id', true);
    clock timestamptz := clock_timestamp();
    known uuid[];
    each uuid;
BEGIN
    IF who IS NULL OR {BOUND} THEN
        RETURN;
    END IF;
    known := ARRAY(SELECT d.tenant_id FROM suppliers.directory d WHERE d.person_id = who ORDER BY 1 LIMIT 50);
    FOREACH each IN ARRAY known LOOP
        PERFORM set_config('app.tenant_id', each::text, true);
        RETURN QUERY
            SELECT t.id, t.name, s.name, p.accepted_at IS NOT NULL, p.answer_by, p.ends_at FROM suppliers.people p
            JOIN suppliers.suppliers s ON s.tenant_id = p.tenant_id AND s.id = p.supplier_id
            JOIN tenancy.tenants t ON t.id = p.tenant_id
            WHERE p.tenant_id = each AND p.person_id = who AND p.ended_at IS NULL AND p.ends_at > clock
              AND (p.accepted_at IS NOT NULL OR p.answer_by > clock) AND s.ended_at IS NULL AND t.status = 'active';
    END LOOP;
    PERFORM set_config('app.tenant_id', coalesce(before, ''), true);
END
$$
"""  # noqa: S608 - module constants only

EVENT = """
        INSERT INTO audit.events (tenant_id, id, actor_type, actor_id, action, target_type, target_id, details)
"""
# Whether the person has access now: a person who had already accepted has, and nothing is written again.
ACCEPT = f"""
CREATE FUNCTION supplier_portal.accept() RETURNS boolean
LANGUAGE plpgsql VOLATILE SECURITY DEFINER {SAFE} AS $$
DECLARE
    tenant uuid := {TENANT};
    who text := {PERSON};
    clock timestamptz := clock_timestamp();
    accepted record;
BEGIN
    IF tenant IS NULL OR who IS NULL OR {BOUND} THEN
        RETURN false;
    END IF;
    UPDATE suppliers.people p SET accepted_at = clock FROM suppliers.suppliers s, tenancy.tenants t
    WHERE p.tenant_id = tenant AND p.person_id = who AND p.accepted_at IS NULL AND p.ended_at IS NULL
      AND p.answer_by > clock AND s.tenant_id = p.tenant_id AND s.id = p.supplier_id AND s.ended_at IS NULL
      AND t.id = p.tenant_id AND t.status = 'active'
    RETURNING p.id, p.supplier_id INTO accepted;
    IF FOUND THEN
{EVENT}
        VALUES (tenant, gen_random_uuid(), 'supplier_user', who, 'supplier_person.accepted', 'supplier_person',
                accepted.id::text, jsonb_build_object('supplier_id', accepted.supplier_id));
        RETURN true;
    END IF;
    RETURN (suppliers.reading()).person IS NOT NULL;
END
$$
"""  # noqa: S608 - module constants only

MARK_OPENED = f"""
CREATE FUNCTION supplier_portal.mark_opened(copy uuid) RETURNS boolean
LANGUAGE plpgsql VOLATILE SECURITY DEFINER {SAFE} AS $$
DECLARE
    reader suppliers.access := suppliers.reading();
BEGIN
    IF reader.person IS NULL OR NOT EXISTS (
        SELECT 1 FROM suppliers.copies c WHERE c.tenant_id = reader.tenant_id AND c.id = copy
        AND c.supplier_id = reader.supplier_id AND c.status = 'open'
    ) THEN
        RETURN false;
    END IF;
    INSERT INTO suppliers.copy_openings (tenant_id, copy_id, person, opened_at)
    VALUES (reader.tenant_id, copy, reader.person, clock_timestamp()) ON CONFLICT DO NOTHING;
    IF FOUND THEN
{EVENT}
        VALUES (reader.tenant_id, gen_random_uuid(), 'supplier_user', {PERSON}, 'supplier_copy.opened',
                'supplier_copy', copy::text, jsonb_build_object('supplier_id', reader.supplier_id));
    END IF;
    RETURN true;
END
$$
"""  # noqa: S608 - module constants only

# For whoever deletes accounts: whether any tenant has let the person in, and never which.
ELSEWHERE = f"""
CREATE FUNCTION suppliers.has_customers(who text) RETURNS boolean
LANGUAGE plpgsql VOLATILE SECURITY DEFINER {SAFE} AS $$
DECLARE
    before text := current_setting('app.supplier_person', true);
    answer boolean;
BEGIN
    IF {BOUND} THEN
        RAISE EXCEPTION 'the directory is read under row-level security only' {REFUSED};
    END IF;
    PERFORM set_config('app.supplier_person', who, true);
    answer := EXISTS (SELECT 1 FROM suppliers.directory d WHERE d.person_id = who);
    PERFORM set_config('app.supplier_person', coalesce(before, ''), true);
    RETURN answer;
END
$$
"""  # noqa: S608 - module constants only

COPIES = f"""
CREATE FUNCTION supplier_portal.copies()
RETURNS TABLE (id uuid, name text, by_location boolean, starts date[], lines integer, plan_published_at timestamptz,
               sent_at timestamptz)
LANGUAGE plpgsql VOLATILE SECURITY DEFINER {SAFE} AS $$
#variable_conflict use_column
DECLARE
    reader suppliers.access := suppliers.reading();
BEGIN
    IF reader.person IS NULL THEN
        RETURN;
    END IF;
    RETURN QUERY
        SELECT c.id, c.name, c.by_location, c.starts, c.lines, c.plan_published_at, c.sent_at FROM suppliers.copies c
        WHERE c.tenant_id = reader.tenant_id AND c.supplier_id = reader.supplier_id AND c.status = 'open'
        ORDER BY c.sent_at DESC, c.id DESC LIMIT 100;
END
$$
"""  # noqa: S608 - module constants only
# The lines after `place`, of an open copy of the person's supplier.
COPY_LINES = f"""
CREATE FUNCTION supplier_portal.copy_lines(copy uuid, after integer, most integer)
RETURNS TABLE (place integer, item_code text, own_code text, description text, unit text, location_code text,
               location_name text, quantities double precision[])
LANGUAGE plpgsql VOLATILE SECURITY DEFINER {SAFE} AS $$
#variable_conflict use_column
DECLARE
    reader suppliers.access := suppliers.reading();
BEGIN
    IF reader.person IS NULL OR NOT EXISTS (
        SELECT 1 FROM suppliers.copies c WHERE c.tenant_id = reader.tenant_id AND c.id = copy
        AND c.supplier_id = reader.supplier_id AND c.status = 'open'
    ) THEN
        RETURN;
    END IF;
    RETURN QUERY
        SELECT l.place, l.item_code, l.own_code, l.description, l.unit, l.location_code, l.location_name, l.quantities
        FROM suppliers.copy_lines l WHERE l.tenant_id = reader.tenant_id AND l.copy_id = copy AND l.place > after
        ORDER BY l.place LIMIT least(most, 201);  -- a page, and one more that says whether there is another
END
$$
"""  # noqa: S608 - module constants only
PORTAL_FUNCTIONS = (
    "customers()",
    "accept()",
    "copies()",
    "copy_lines(uuid, integer, integer)",
    "mark_opened(uuid)",
)

GRANTS = (
    "GRANT USAGE ON SCHEMA suppliers TO api_rt, worker_rt, identity_rt, offboard_rt, subject_rt",
    "GRANT SELECT, INSERT (tenant_id, id, code, name, created_by), UPDATE (code, name, ended_by, ended_at) "
    "ON suppliers.suppliers TO api_rt",
    "GRANT SELECT, INSERT (tenant_id, id, supplier_id, email, locale, invited_by), "
    "UPDATE (renewed_at, ended_by, ended_at) ON suppliers.people TO api_rt",
    "GRANT SELECT, UPDATE (email, person_id, mailed_at, ended_at, error_code, tried_at) ON suppliers.people "
    "TO identity_rt",
    "GRANT SELECT, INSERT (tenant_id, id, supplier_id, name, scope, by_location, locations, periods, revision, lines, "
    "created_by), UPDATE (name, scope, by_location, locations, periods, revision, lines, changed_by, "
    "changed_at, ended_by, ended_at) ON suppliers.shares TO api_rt",
    "GRANT SELECT, INSERT, DELETE ON suppliers.share_items TO api_rt",
    "GRANT SELECT ON suppliers.shares, suppliers.share_items, suppliers.copies TO worker_rt",
    "GRANT SELECT, INSERT (tenant_id, id, share_id, supplier_id, share_revision, name, by_location, plan_version_id, "
    "plan_published_at, edits_seq, requested_by), UPDATE (status, sent_by, closed_by) ON suppliers.copies TO api_rt",
    "GRANT UPDATE (status, error_code, starts, lines, missing, missing_locations, lines_deleted_at, tried_at) "
    "ON suppliers.copies TO worker_rt",
    "GRANT SELECT ON suppliers.copy_lines, suppliers.copy_openings TO api_rt",
    "GRANT SELECT, INSERT, DELETE ON suppliers.copy_lines TO worker_rt",
    "GRANT EXECUTE ON FUNCTION suppliers.has_customers(text) TO identity_rt, offboard_rt",
    "GRANT USAGE ON SCHEMA supplier_portal TO supplier_rt",
    "GRANT SELECT (tenant_id, id, person_id, email, ended_at), UPDATE (email, ended_at) ON suppliers.people "
    "TO offboard_rt",
    # Of a record of the tenant: ids, times and who made it, never what it says (ADR-0027).
    "GRANT SELECT (tenant_id, id, person_id, email, locale, invited_by, invited_at, accepted_at, renewed_at, ends_at, "
    "ended_by, ended_at), UPDATE (email, ended_at) ON suppliers.people TO subject_rt",
    "GRANT SELECT ON suppliers.copy_openings TO subject_rt",
    "GRANT SELECT (tenant_id, id, created_by, created_at, ended_by, ended_at) ON suppliers.suppliers TO subject_rt",
    "GRANT SELECT (tenant_id, id, created_by, created_at, changed_by, changed_at, ended_by, ended_at) "
    "ON suppliers.shares TO subject_rt",
    "GRANT SELECT (tenant_id, id, requested_by, requested_at, sent_by, sent_at, closed_by, closed_at) "
    "ON suppliers.copies TO subject_rt",
)
# The worker writes the lines of a copy that it prepares, and deletes those that nobody has read for 90 days.
OF_COPY = "SELECT 1 FROM suppliers.copies c WHERE c.tenant_id = copy_lines.tenant_id AND c.id = copy_lines.copy_id"
POLICIES = (
    "CREATE POLICY copy_lines_worker_writes ON suppliers.copy_lines AS RESTRICTIVE FOR INSERT TO worker_rt "
    f"WITH CHECK (EXISTS ({OF_COPY} AND c.status = 'preparing'))",
    "CREATE POLICY copy_lines_worker_deletes ON suppliers.copy_lines AS RESTRICTIVE FOR DELETE TO worker_rt "
    f"USING (EXISTS ({OF_COPY} AND (c.status = 'preparing' OR c.closed_at < now() - interval '90 days')))",
    # The one policy that shows rows of several tenants (horizon.core.tenant_tables.PERSON_DIRECTORY).
    f"CREATE POLICY of_the_person ON suppliers.directory FOR SELECT TO horizon_owner USING (person_id = {PERSON})",
)
TRIGGERS = (
    ("people_steps", "BEFORE INSERT OR UPDATE ON suppliers.people FOR EACH ROW", "people_steps"),
    ("people_follow", "AFTER INSERT OR UPDATE ON suppliers.people FOR EACH ROW", "people_follow"),
    ("suppliers_end", "BEFORE UPDATE ON suppliers.suppliers FOR EACH ROW", "ends_once"),
    ("shares_end", "BEFORE UPDATE ON suppliers.shares FOR EACH ROW", "ends_once"),
    ("copy_steps", "BEFORE UPDATE ON suppliers.copies FOR EACH ROW", "copy_steps"),
    ("copy_follow", "AFTER INSERT OR UPDATE ON suppliers.copies FOR EACH ROW", "copy_follow"),
    (
        "lines_written",
        "AFTER INSERT ON suppliers.copy_lines REFERENCING NEW TABLE AS changed FOR EACH STATEMENT",
        "copy_line_steps",
    ),
    (
        "lines_deleted",
        "AFTER DELETE ON suppliers.copy_lines REFERENCING OLD TABLE AS changed FOR EACH STATEMENT",
        "copy_line_steps",
    ),
)


def _actor_types(*types: str, checked: str = "") -> None:
    allowed = ", ".join(f"'{name}'" for name in types)
    op.execute(
        "ALTER TABLE audit.events DROP CONSTRAINT events_actor_type_check, "
        f"ADD CONSTRAINT events_actor_type_check CHECK (actor_type IN ({allowed})){checked}"
    )


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.execute("CREATE SCHEMA suppliers")
    op.execute("CREATE SCHEMA supplier_portal")
    for name, table in TABLES.items():
        op.execute(table)
        for statement in tenant_isolation_statements(name, schema="suppliers"):
            op.execute(statement)
    for index in INDEXES:
        op.execute(index)
    op.execute(ACCESS)
    steps = (PEOPLE_STEPS, PEOPLE_FOLLOW, ENDS_ONCE, COPY_STEPS, COPY_FOLLOW, LINE_STEPS)
    for function in (*steps, READING, CUSTOMERS, ACCEPT, COPIES, COPY_LINES, MARK_OPENED, ELSEWHERE):
        op.execute(function)
    op.execute("REVOKE ALL ON ALL FUNCTIONS IN SCHEMA suppliers, supplier_portal FROM PUBLIC")
    for name, when, function in TRIGGERS:
        op.execute(f"CREATE TRIGGER {name} {when} EXECUTE FUNCTION suppliers.{function}()")
    for statement in (*POLICIES, *GRANTS):
        op.execute(statement)
    for function in PORTAL_FUNCTIONS:
        op.execute(f"GRANT EXECUTE ON FUNCTION supplier_portal.{function} TO supplier_rt")
    # Not validated: every row passed the list before, which this one contains, and a look at them all would hold up
    # every audited change meanwhile.
    _actor_types(*ACTORS, "supplier_user", checked=" NOT VALID")


def downgrade() -> None:
    """Suppliers, their people and everything sent to them go. The accounts stay in the realm."""
    op.execute("SET LOCAL lock_timeout = '5s'")
    _actor_types(*ACTORS, checked=" NOT VALID")  # the log is append-only: the old check holds for new rows only
    for function in PORTAL_FUNCTIONS:
        op.execute(f"DROP FUNCTION supplier_portal.{function}")
    op.execute("DROP SCHEMA supplier_portal")
    for name in reversed(TABLES):
        op.execute(f"DROP TABLE suppliers.{name}")
    op.execute("DROP FUNCTION suppliers.has_customers(text)")
    op.execute("DROP FUNCTION suppliers.reading()")
    op.execute("DROP TYPE suppliers.access")
    for function in sorted({function for _, _, function in TRIGGERS}):
        op.execute(f"DROP FUNCTION suppliers.{function}()")
    op.execute("DROP SCHEMA suppliers")
    op.execute("DELETE FROM core.due_work WHERE kind IN ('supplier-access', 'supplier-copies')")
