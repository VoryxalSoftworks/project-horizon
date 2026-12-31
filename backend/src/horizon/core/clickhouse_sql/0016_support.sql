-- Support reads the numbers of forecasts and plans while a tenant allows it (issue #596, ADR-0034).
--
-- PostgreSQL alone decides. For each recorded read of an open access it gives the console a key that is good for a few
-- seconds, for one tenant and one thing to look at. This store has the SHA-256 of the keys, which a worker copies when an
-- access is approved, and shows the rows of the tenant whose key the query brings in the setting `SQL_support_key`.
-- Without a key that is good now there is no row. A key cannot be made from its hash.
--
-- The login, `<database>_support`, may read the views below and nothing else. Their rights are those of two users that
-- nobody can sign in as, one for each thing, and the condition is a row policy of these users on each table behind a
-- view. It is not in the views: the store may run a filter of the caller before a view's own condition, and an error of
-- that filter would tell what another tenant's rows hold. A row policy is read before any filter. For the same reason
-- no view reads a table of the engine Merge, over which the caller's filter does come first.
--
-- The two users that sign in are made by the migration job (horizon.core.clickhouse_support).

CREATE TABLE IF NOT EXISTS ${database}.support_keys${on_cluster}
(
    tenant_id   UUID,
    access_id   UUID,
    what        LowCardinality(String),        -- run_numbers or plan_numbers
    key_hash    FixedString(64),               -- the SHA-256 of the key, in hexadecimal
    valid_from  DateTime64(3, 'UTC'),
    valid_until DateTime64(3, 'UTC')
)
ENGINE = ${Replicated}MergeTree
ORDER BY key_hash
TTL toDateTime(valid_until) + INTERVAL 1 DAY
SETTINGS non_replicated_deduplication_window = 10000;

-- ---- run_numbers ----------------------------------------------------------------------------------------- --

CREATE USER IF NOT EXISTS ${database}_support_run
    IDENTIFIED WITH sha256_hash BY '0000000000000000000000000000000000000000000000000000000000000000' HOST NONE;

GRANT SELECT ON ${database}.support_keys TO ${database}_support_run;
CREATE ROW POLICY IF NOT EXISTS ${database}_support_run ON ${database}.support_keys
    USING key_hash = lower(hex(SHA256(getSetting('SQL_support_key')))) AND what = 'run_numbers'
          AND valid_from <= now64(3) AND valid_until > now64(3)
    TO ${database}_support_run;

GRANT SELECT ON ${database}.forecast TO ${database}_support_run;
CREATE ROW POLICY IF NOT EXISTS ${database}_support_run ON ${database}.forecast
    USING tenant_id = (
        SELECT any(tenant_id) FROM ${database}.support_keys
        WHERE key_hash = lower(hex(SHA256(getSetting('SQL_support_key')))) AND what = 'run_numbers'
          AND valid_from <= now64(3) AND valid_until > now64(3)
        HAVING uniqExact(tenant_id) = 1
    ) TO ${database}_support_run;

GRANT SELECT ON ${database}.demand_history TO ${database}_support_run;
CREATE ROW POLICY IF NOT EXISTS ${database}_support_run ON ${database}.demand_history
    USING tenant_id = (
        SELECT any(tenant_id) FROM ${database}.support_keys
        WHERE key_hash = lower(hex(SHA256(getSetting('SQL_support_key')))) AND what = 'run_numbers'
          AND valid_from <= now64(3) AND valid_until > now64(3)
        HAVING uniqExact(tenant_id) = 1
    ) TO ${database}_support_run;

GRANT SELECT ON ${database}.snapshot_files TO ${database}_support_run;
CREATE ROW POLICY IF NOT EXISTS ${database}_support_run ON ${database}.snapshot_files
    USING tenant_id = (
        SELECT any(tenant_id) FROM ${database}.support_keys
        WHERE key_hash = lower(hex(SHA256(getSetting('SQL_support_key')))) AND what = 'run_numbers'
          AND valid_from <= now64(3) AND valid_until > now64(3)
        HAVING uniqExact(tenant_id) = 1
    ) TO ${database}_support_run;

CREATE VIEW IF NOT EXISTS ${database}.support_run_key${on_cluster}
    DEFINER = ${database}_support_run SQL SECURITY DEFINER
    AS SELECT valid_until FROM ${database}.support_keys;
CREATE VIEW IF NOT EXISTS ${database}.support_run_forecast${on_cluster}
    DEFINER = ${database}_support_run SQL SECURITY DEFINER
    AS SELECT run_id, series_id, item_code, location_code, customer_code, channel_code, demand_type, period_start, lag, model,
           forecast, quantile_levels, quantiles
    FROM ${database}.forecast;
CREATE VIEW IF NOT EXISTS ${database}.support_run_history${on_cluster}
    DEFINER = ${database}_support_run SQL SECURITY DEFINER
    AS SELECT source, series_id, period_start, quantity
    FROM ${database}.demand_history;
CREATE VIEW IF NOT EXISTS ${database}.support_run_files${on_cluster}
    DEFINER = ${database}_support_run SQL SECURITY DEFINER
    AS SELECT snapshot_id, source
    FROM ${database}.snapshot_files;

-- ---- plan_numbers ----------------------------------------------------------------------------------------- --

CREATE USER IF NOT EXISTS ${database}_support_plan
    IDENTIFIED WITH sha256_hash BY '0000000000000000000000000000000000000000000000000000000000000000' HOST NONE;

GRANT SELECT ON ${database}.support_keys TO ${database}_support_plan;
CREATE ROW POLICY IF NOT EXISTS ${database}_support_plan ON ${database}.support_keys
    USING key_hash = lower(hex(SHA256(getSetting('SQL_support_key')))) AND what = 'plan_numbers'
          AND valid_from <= now64(3) AND valid_until > now64(3)
    TO ${database}_support_plan;

GRANT SELECT ON ${database}.forecast_series TO ${database}_support_plan;
CREATE ROW POLICY IF NOT EXISTS ${database}_support_plan ON ${database}.forecast_series
    USING tenant_id = (
        SELECT any(tenant_id) FROM ${database}.support_keys
        WHERE key_hash = lower(hex(SHA256(getSetting('SQL_support_key')))) AND what = 'plan_numbers'
          AND valid_from <= now64(3) AND valid_until > now64(3)
        HAVING uniqExact(tenant_id) = 1
    ) TO ${database}_support_plan;

GRANT SELECT ON ${database}.forecast_series_by_code TO ${database}_support_plan;
CREATE ROW POLICY IF NOT EXISTS ${database}_support_plan ON ${database}.forecast_series_by_code
    USING tenant_id = (
        SELECT any(tenant_id) FROM ${database}.support_keys
        WHERE key_hash = lower(hex(SHA256(getSetting('SQL_support_key')))) AND what = 'plan_numbers'
          AND valid_from <= now64(3) AND valid_until > now64(3)
        HAVING uniqExact(tenant_id) = 1
    ) TO ${database}_support_plan;

GRANT SELECT ON ${database}.plan_edits TO ${database}_support_plan;
CREATE ROW POLICY IF NOT EXISTS ${database}_support_plan ON ${database}.plan_edits
    USING tenant_id = (
        SELECT any(tenant_id) FROM ${database}.support_keys
        WHERE key_hash = lower(hex(SHA256(getSetting('SQL_support_key')))) AND what = 'plan_numbers'
          AND valid_from <= now64(3) AND valid_until > now64(3)
        HAVING uniqExact(tenant_id) = 1
    ) TO ${database}_support_plan;

GRANT SELECT ON ${database}.plan_edits_by_code TO ${database}_support_plan;
CREATE ROW POLICY IF NOT EXISTS ${database}_support_plan ON ${database}.plan_edits_by_code
    USING tenant_id = (
        SELECT any(tenant_id) FROM ${database}.support_keys
        WHERE key_hash = lower(hex(SHA256(getSetting('SQL_support_key')))) AND what = 'plan_numbers'
          AND valid_from <= now64(3) AND valid_until > now64(3)
        HAVING uniqExact(tenant_id) = 1
    ) TO ${database}_support_plan;

GRANT SELECT ON ${database}.plan_folds TO ${database}_support_plan;
CREATE ROW POLICY IF NOT EXISTS ${database}_support_plan ON ${database}.plan_folds
    USING tenant_id = (
        SELECT any(tenant_id) FROM ${database}.support_keys
        WHERE key_hash = lower(hex(SHA256(getSetting('SQL_support_key')))) AND what = 'plan_numbers'
          AND valid_from <= now64(3) AND valid_until > now64(3)
        HAVING uniqExact(tenant_id) = 1
    ) TO ${database}_support_plan;

GRANT SELECT ON ${database}.plan_folds_by_code TO ${database}_support_plan;
CREATE ROW POLICY IF NOT EXISTS ${database}_support_plan ON ${database}.plan_folds_by_code
    USING tenant_id = (
        SELECT any(tenant_id) FROM ${database}.support_keys
        WHERE key_hash = lower(hex(SHA256(getSetting('SQL_support_key')))) AND what = 'plan_numbers'
          AND valid_from <= now64(3) AND valid_until > now64(3)
        HAVING uniqExact(tenant_id) = 1
    ) TO ${database}_support_plan;

CREATE VIEW IF NOT EXISTS ${database}.support_plan_key${on_cluster}
    DEFINER = ${database}_support_plan SQL SECURITY DEFINER
    AS SELECT valid_until FROM ${database}.support_keys;
CREATE VIEW IF NOT EXISTS ${database}.support_plan_series${on_cluster}
    DEFINER = ${database}_support_plan SQL SECURITY DEFINER
    AS SELECT run_id, series_id, item_code, location_code, customer_code, channel_code, demand_type, first_lag, first_period, forecast
    FROM ${database}.forecast_series;
CREATE VIEW IF NOT EXISTS ${database}.support_plan_series_by_code${on_cluster}
    DEFINER = ${database}_support_plan SQL SECURITY DEFINER
    AS SELECT run_id, series_id, item_code, location_code, customer_code, channel_code, demand_type, first_lag, first_period, forecast
    FROM ${database}.forecast_series_by_code;
CREATE VIEW IF NOT EXISTS ${database}.support_plan_edits${on_cluster}
    DEFINER = ${database}_support_plan SQL SECURITY DEFINER
    AS SELECT plan_version_id, seq, series_id, item_code, location_code, customer_code, channel_code, demand_type, added
    FROM ${database}.plan_edits;
CREATE VIEW IF NOT EXISTS ${database}.support_plan_edits_by_code${on_cluster}
    DEFINER = ${database}_support_plan SQL SECURITY DEFINER
    AS SELECT plan_version_id, seq, series_id, item_code, location_code, customer_code, channel_code, demand_type, added
    FROM ${database}.plan_edits_by_code;
CREATE VIEW IF NOT EXISTS ${database}.support_plan_folds${on_cluster}
    DEFINER = ${database}_support_plan SQL SECURITY DEFINER
    AS SELECT plan_version_id, seq, series_id, item_code, location_code, customer_code, channel_code, demand_type, added
    FROM ${database}.plan_folds;
CREATE VIEW IF NOT EXISTS ${database}.support_plan_folds_by_code${on_cluster}
    DEFINER = ${database}_support_plan SQL SECURITY DEFINER
    AS SELECT plan_version_id, seq, series_id, item_code, location_code, customer_code, channel_code, demand_type, added
    FROM ${database}.plan_folds_by_code;

-- ---- who signs in ---------------------------------------------------------------------------------------- --

CREATE ROLE IF NOT EXISTS ${database}_support;
CREATE ROLE IF NOT EXISTS ${database}_support_writer;

GRANT SELECT ON ${database}.support_run_key TO ${database}_support;
GRANT SELECT ON ${database}.support_run_forecast TO ${database}_support;
GRANT SELECT ON ${database}.support_run_history TO ${database}_support;
GRANT SELECT ON ${database}.support_run_files TO ${database}_support;
GRANT SELECT ON ${database}.support_plan_key TO ${database}_support;
GRANT SELECT ON ${database}.support_plan_series TO ${database}_support;
GRANT SELECT ON ${database}.support_plan_series_by_code TO ${database}_support;
GRANT SELECT ON ${database}.support_plan_edits TO ${database}_support;
GRANT SELECT ON ${database}.support_plan_edits_by_code TO ${database}_support;
GRANT SELECT ON ${database}.support_plan_folds TO ${database}_support;
GRANT SELECT ON ${database}.support_plan_folds_by_code TO ${database}_support;
GRANT INSERT ON ${database}.support_keys TO ${database}_support_writer;

-- `readonly = 1`: the login changes no setting but the key. The caches of answers and of conditions are off: they would
-- outlive a key.
CREATE SETTINGS PROFILE IF NOT EXISTS ${database}_support SETTINGS
    readonly = 1 CONST,
    SQL_support_key = '' CHANGEABLE_IN_READONLY,
    use_query_cache = 0 CONST,
    use_query_condition_cache = 0 CONST,
    priority = 5 CONST,
    max_execution_time = 5 CONST,
    max_threads = 2 CONST,
    max_memory_usage = 500000000 CONST,
    max_result_rows = 10000 CONST,
    max_concurrent_queries_for_user = 5 CONST;

CREATE SETTINGS PROFILE IF NOT EXISTS ${database}_support_writer SETTINGS
    priority = 10 CONST,
    max_execution_time = 60 MAX 60,
    max_threads = 1 MAX 1,
    max_memory_usage = 500000000 MAX 500000000,
    max_concurrent_queries_for_user = 10 CONST;
