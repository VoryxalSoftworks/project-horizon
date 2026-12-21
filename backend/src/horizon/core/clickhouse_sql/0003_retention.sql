-- Projection retention (issue #281, 02-data-platform §4.4): the one identity that deletes projection rows.
-- Row policies do not limit deletes, so no tenant user may delete: a tenant's batch user stays insert-only, and
-- this identity, which the worker's retention code alone uses, deletes only with an explicit
-- `tenant_id = …` built from PostgreSQL's run records in the tenant's context. Its user,
-- `<database>_retention`, is made by horizon.core.clickhouse.provision_retention.

CREATE ROLE IF NOT EXISTS ${database}_retention;

GRANT ALTER DELETE ON ${database}.forecast TO ${database}_retention;
GRANT ALTER DELETE ON ${database}.demand_history TO ${database}_retention;
GRANT ALTER DELETE ON ${database}.snapshot_files TO ${database}_retention;

-- Batch class: lowest priority, a few threads, two statements at once (02-data-platform §4.5).
CREATE SETTINGS PROFILE IF NOT EXISTS ${database}_retention SETTINGS
    priority = 10 CONST,
    max_execution_time = 600 MAX 600,
    max_threads = 4 MAX 4,
    max_memory_usage = 1000000000 MAX 1000000000,
    max_concurrent_queries_for_user = 2 CONST;
