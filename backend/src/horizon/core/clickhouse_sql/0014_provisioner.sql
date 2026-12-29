-- The identity of the process that creates tenants (issue #550, ADR-0031). That process is always on, so it does not
-- hold the administrator: this role makes and changes the users of tenants, `t_*`, and gives them the two roles of
-- tenants. It drops nothing, and changes no other user's password, no other role, and no table or policy. It can give
-- the two roles to any user and take them away: ClickHouse cannot limit that by name. Its user, `<database>_provisioner`, is
-- made by horizon.core.clickhouse.ensure_provisioner.

CREATE ROLE IF NOT EXISTS ${database}_provisioner;

GRANT CREATE USER, ALTER USER ON t_* TO ${database}_provisioner;
GRANT ${database}_reader, ${database}_batch TO ${database}_provisioner WITH ADMIN OPTION;

-- To give a role is to hold it, so without this the process could name a tenant in a setting and read its rows. The
-- policy is on the whole database: a table added later is covered.
CREATE ROW POLICY IF NOT EXISTS ${database}_provisioner_sees_nothing ON ${database}.*
    USING 0 AS restrictive TO ${database}_provisioner;
