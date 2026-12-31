-- What makes the users of tenants (issue #608, ADR-0031). The process that creates tenants no longer signs in here: a
-- worker, which holds the key of the passwords anyway, makes their users with this role. It can only create users named
-- `t_*` and give them the two roles of tenants. Without ALTER USER it changes no password, setting or name of a user
-- that exists. Its user, `<database>_tenant_users`, is made by horizon.core.clickhouse.ensure_service_users.

CREATE ROLE IF NOT EXISTS ${database}_tenant_users;

GRANT CREATE USER ON t_* TO ${database}_tenant_users;
GRANT ${database}_reader, ${database}_batch TO ${database}_tenant_users WITH ADMIN OPTION;

-- To give a role is to hold it: without this it could read as a tenant does.
CREATE ROW POLICY IF NOT EXISTS ${database}_tenant_users_see_nothing ON ${database}.*
    USING 0 AS restrictive TO ${database}_tenant_users;

-- A user reads only under the name of the tenant in its setting: `t_<tenant>` or `t_<tenant>_batch`. So a user made
-- under any other name, or given a role of tenants, reads nothing, whatever tenant its setting names. It is on the
-- whole database: a table added later is covered. No column is in the condition, so it is worked out once a query.
CREATE ROW POLICY IF NOT EXISTS ${database}_own_name ON ${database}.*
    USING currentUser() IN (
        concat('t_', replaceAll(toString(toUUID(getSetting('SQL_tenant_id'))), '-', '')),
        concat('t_', replaceAll(toString(toUUID(getSetting('SQL_tenant_id'))), '-', ''), '_batch')
    ) AS restrictive TO ${database}_reader, ${database}_batch;

-- The user that the provisioner had (0014).
DROP USER IF EXISTS ${database}_provisioner;
DROP ROW POLICY IF EXISTS ${database}_provisioner_sees_nothing ON ${database}.*;
DROP ROLE IF EXISTS ${database}_provisioner;
