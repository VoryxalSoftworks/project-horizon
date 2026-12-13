-- Tenant identities (08-multi-tenancy-and-security §4.2, ADR-0016) and workload classes (02-data-platform §4.5).
-- The users themselves are made per tenant by horizon.core.clickhouse.provision_tenant, with these roles and
-- profiles and their tenant fixed by a CONST setting.

CREATE ROLE IF NOT EXISTS ${database}_reader;
CREATE ROLE IF NOT EXISTS ${database}_batch;

GRANT SELECT ON ${database}.forecast TO ${database}_reader;
GRANT SELECT ON ${database}.demand_history TO ${database}_reader;
GRANT SELECT ON ${database}.snapshot_files TO ${database}_reader;

-- Insert only: a loader cannot read, change or delete what is there.
GRANT INSERT ON ${database}.forecast TO ${database}_batch;
GRANT INSERT ON ${database}.demand_history TO ${database}_batch;
GRANT INSERT ON ${database}.snapshot_files TO ${database}_batch;

-- Every tenant table: a tenant user sees its tenant's rows, whatever the query's filter. A user without the
-- setting cannot read at all: getSetting fails. The tenant policy is restrictive, so it holds whatever other
-- policy a role gets later (a row must pass every restrictive policy); `_rows` is the permissive one that lets
-- the roles read at all.
CREATE ROW POLICY IF NOT EXISTS ${database}_rows ON ${database}.forecast
    USING 1 AS permissive TO ${database}_reader, ${database}_batch;
CREATE ROW POLICY IF NOT EXISTS ${database}_own_tenant ON ${database}.forecast
    USING tenant_id = toUUID(getSetting('SQL_tenant_id')) AS restrictive TO ${database}_reader, ${database}_batch;
CREATE ROW POLICY IF NOT EXISTS ${database}_rows ON ${database}.demand_history
    USING 1 AS permissive TO ${database}_reader, ${database}_batch;
CREATE ROW POLICY IF NOT EXISTS ${database}_own_tenant ON ${database}.demand_history
    USING tenant_id = toUUID(getSetting('SQL_tenant_id')) AS restrictive TO ${database}_reader, ${database}_batch;
CREATE ROW POLICY IF NOT EXISTS ${database}_rows ON ${database}.snapshot_files
    USING 1 AS permissive TO ${database}_reader, ${database}_batch;
CREATE ROW POLICY IF NOT EXISTS ${database}_own_tenant ON ${database}.snapshot_files
    USING tenant_id = toUUID(getSetting('SQL_tenant_id')) AS restrictive TO ${database}_reader, ${database}_batch;

-- Interactive: grid and dashboard reads. Highest priority, short queries, 20 at once per tenant. CONST and MAX
-- are enforced by the server: a client cannot lift them.
CREATE SETTINGS PROFILE IF NOT EXISTS ${database}_interactive SETTINGS
    readonly = 2 CONST,
    priority = 1 CONST,
    max_execution_time = 10 MAX 10,
    max_threads = 8 MAX 8,
    max_memory_usage = 1000000000 MAX 1000000000,
    max_result_rows = 1000000 MAX 1000000,
    max_concurrent_queries_for_user = 20 CONST;

-- Batch: loads. Lowest priority, 4 threads, one query at a time per tenant, so one tenant's load never takes the
-- cluster and another tenant's load is not held by it.
CREATE SETTINGS PROFILE IF NOT EXISTS ${database}_batch SETTINGS
    priority = 10 CONST,
    max_execution_time = 600 MAX 600,
    max_threads = 4 MAX 4,
    max_insert_threads = 2 MAX 2,
    max_memory_usage = 1000000000 MAX 1000000000,
    max_concurrent_queries_for_user = 1 CONST;
