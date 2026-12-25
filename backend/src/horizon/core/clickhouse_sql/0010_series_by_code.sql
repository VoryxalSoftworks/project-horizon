-- The grid's tables ordered by the codes of the series (issue #476, 02-data-platform §4.3). `forecast_series`,
-- `forecast_errors`, `plan_edits` and `plan_folds` are ordered by a hash of them, so a page of the grid read all of a
-- run. Same columns; `HORIZON_SERIES_BY_CODE` says whether new rows go to these, and the rows of before stay where
-- they are. An edit, a fold or the errors of a run are in one of the two tables. The forecast of a run may be in both,
-- and `planning.grid_loads` says which is read. The `_all` tables read both, under the row policies of each.

CREATE TABLE IF NOT EXISTS ${database}.forecast_series_by_code${on_cluster}
(
    tenant_id       UUID,
    run_id          UUID,
    run_date        Date,                      -- the run's creation day: partitions only
    source          LowCardinality(String),    -- the SHA-256 of the lake part
    series_id       UInt64,                    -- as in `forecast`
    item_code       String,
    location_code   String,
    customer_code   String,
    channel_code    String,
    demand_type     LowCardinality(String),
    first_lag       UInt16,
    first_period    Date,                      -- the start of the period at `first_lag`
    cells           UInt32,                    -- the rows of the lake part it was made from
    forecast        Array(Float64),
    CONSTRAINT own_tenant CHECK tenant_id = toUUID(getSetting('SQL_tenant_id'))
)
ENGINE = ${Replicated}MergeTree
PARTITION BY toYYYYMM(run_date)
ORDER BY (tenant_id, run_id, item_code, location_code, customer_code, channel_code, demand_type, series_id)
SETTINGS non_replicated_deduplication_window = 10000;

GRANT SELECT ON ${database}.forecast_series_by_code TO ${database}_reader;
GRANT INSERT ON ${database}.forecast_series_by_code TO ${database}_batch;

CREATE ROW POLICY IF NOT EXISTS ${database}_rows ON ${database}.forecast_series_by_code
    USING 1 AS permissive TO ${database}_reader, ${database}_batch;
CREATE ROW POLICY IF NOT EXISTS ${database}_own_tenant ON ${database}.forecast_series_by_code
    USING tenant_id = toUUID(getSetting('SQL_tenant_id')) AS restrictive TO ${database}_reader, ${database}_batch;

CREATE TABLE IF NOT EXISTS ${database}.forecast_errors_by_code${on_cluster}
(
    tenant_id       UUID,
    run_id          UUID,
    run_date        Date,                      -- the run's creation day: partitions only
    source          LowCardinality(String),    -- the SHA-256 of the lake part
    series_id       UInt64,                    -- as in `forecast`
    item_code       String,
    location_code   String,
    customer_code   String,
    channel_code    String,
    demand_type     LowCardinality(String),
    errors          Array(Nullable(Float32)),  -- null where nothing was scored: the sum of a group skips it
    CONSTRAINT own_tenant CHECK tenant_id = toUUID(getSetting('SQL_tenant_id'))
)
ENGINE = ${Replicated}MergeTree
PARTITION BY toYYYYMM(run_date)
ORDER BY (tenant_id, run_id, item_code, location_code, customer_code, channel_code, demand_type, series_id)
SETTINGS non_replicated_deduplication_window = 10000;

GRANT SELECT ON ${database}.forecast_errors_by_code TO ${database}_reader;
GRANT INSERT ON ${database}.forecast_errors_by_code TO ${database}_batch;

CREATE ROW POLICY IF NOT EXISTS ${database}_rows ON ${database}.forecast_errors_by_code
    USING 1 AS permissive TO ${database}_reader, ${database}_batch;
CREATE ROW POLICY IF NOT EXISTS ${database}_own_tenant ON ${database}.forecast_errors_by_code
    USING tenant_id = toUUID(getSetting('SQL_tenant_id')) AS restrictive TO ${database}_reader, ${database}_batch;

CREATE TABLE IF NOT EXISTS ${database}.forecast_errors_all${on_cluster}
AS ${database}.forecast_errors_by_code
ENGINE = Merge(${database}, '^forecast_errors(_by_code)?$');

GRANT SELECT ON ${database}.forecast_errors_all TO ${database}_reader;

CREATE TABLE IF NOT EXISTS ${database}.plan_edits_by_code${on_cluster}
(
    tenant_id       UUID,
    plan_version_id UUID,
    seq             UInt32,
    series_id       UInt64,                    -- as in `forecast`
    item_code       String,
    location_code   String,
    customer_code   String,
    channel_code    String,
    demand_type     LowCardinality(String),
    added           Array(Float64),
    CONSTRAINT own_tenant CHECK tenant_id = toUUID(getSetting('SQL_tenant_id'))
)
ENGINE = ${Replicated}MergeTree
ORDER BY (tenant_id, plan_version_id, seq, item_code, location_code, customer_code, channel_code, demand_type, series_id)
SETTINGS non_replicated_deduplication_window = 10000;

GRANT SELECT ON ${database}.plan_edits_by_code TO ${database}_reader;
GRANT INSERT ON ${database}.plan_edits_by_code TO ${database}_batch;

CREATE ROW POLICY IF NOT EXISTS ${database}_rows ON ${database}.plan_edits_by_code
    USING 1 AS permissive TO ${database}_reader, ${database}_batch;
CREATE ROW POLICY IF NOT EXISTS ${database}_own_tenant ON ${database}.plan_edits_by_code
    USING tenant_id = toUUID(getSetting('SQL_tenant_id')) AS restrictive TO ${database}_reader, ${database}_batch;

CREATE TABLE IF NOT EXISTS ${database}.plan_edits_all${on_cluster}
AS ${database}.plan_edits_by_code
ENGINE = Merge(${database}, '^plan_edits(_by_code)?$');

GRANT SELECT ON ${database}.plan_edits_all TO ${database}_reader;

CREATE TABLE IF NOT EXISTS ${database}.plan_folds_by_code${on_cluster}
(
    tenant_id       UUID,
    plan_version_id UUID,
    seq             UInt32,                    -- of the last edit in it
    series_id       UInt64,                    -- as in `forecast`
    item_code       String,
    location_code   String,
    customer_code   String,
    channel_code    String,
    demand_type     LowCardinality(String),
    added           Array(Float64),
    CONSTRAINT own_tenant CHECK tenant_id = toUUID(getSetting('SQL_tenant_id'))
)
ENGINE = ${Replicated}MergeTree
ORDER BY (tenant_id, plan_version_id, seq, item_code, location_code, customer_code, channel_code, demand_type, series_id)
SETTINGS non_replicated_deduplication_window = 10000;

GRANT SELECT ON ${database}.plan_folds_by_code TO ${database}_reader;
GRANT INSERT ON ${database}.plan_folds_by_code TO ${database}_batch;

CREATE ROW POLICY IF NOT EXISTS ${database}_rows ON ${database}.plan_folds_by_code
    USING 1 AS permissive TO ${database}_reader, ${database}_batch;
CREATE ROW POLICY IF NOT EXISTS ${database}_own_tenant ON ${database}.plan_folds_by_code
    USING tenant_id = toUUID(getSetting('SQL_tenant_id')) AS restrictive TO ${database}_reader, ${database}_batch;

CREATE TABLE IF NOT EXISTS ${database}.plan_folds_all${on_cluster}
AS ${database}.plan_folds_by_code
ENGINE = Merge(${database}, '^plan_folds(_by_code)?$');

GRANT SELECT ON ${database}.plan_folds_all TO ${database}_reader;

-- Retention deletes from both tables: a pruned run's errors, and all of an expired run or plan.
GRANT ALTER DELETE ON ${database}.forecast_errors_by_code TO ${database}_retention;
GRANT ALTER DELETE ON ${database}.forecast_series_by_code TO ${database}_retention;
GRANT ALTER DELETE ON ${database}.plan_edits_by_code TO ${database}_retention;
GRANT ALTER DELETE ON ${database}.plan_folds_by_code TO ${database}_retention;
