-- What each series of a run sold in the last year before the run's first period (issue #107, 02-data-platform §4.3):
-- one row per series that has a record there, with its periods in an array, ordered as `forecast_series_by_code`. The
-- edits of a plan that are shared by recent sales read it. It comes from `demand_history`, whose order is by series
-- and period, and goes with the run.
CREATE TABLE IF NOT EXISTS ${database}.history_series_by_code${on_cluster}
(
    tenant_id       UUID,
    run_id          UUID,
    series_id       UInt64,                    -- as in `forecast`
    item_code       String,
    location_code   String,
    customer_code   String,
    channel_code    String,
    demand_type     LowCardinality(String),
    sold            Array(Float64),            -- the last one is the period before the run's first
    CONSTRAINT own_tenant CHECK tenant_id = toUUID(getSetting('SQL_tenant_id'))
)
ENGINE = ${Replicated}MergeTree
ORDER BY (tenant_id, run_id, item_code, location_code, customer_code, channel_code, demand_type, series_id)
SETTINGS non_replicated_deduplication_window = 10000;

GRANT SELECT ON ${database}.history_series_by_code TO ${database}_reader;
GRANT INSERT ON ${database}.history_series_by_code TO ${database}_batch;
GRANT ALTER DELETE ON ${database}.history_series_by_code TO ${database}_retention;

CREATE ROW POLICY IF NOT EXISTS ${database}_rows ON ${database}.history_series_by_code
    USING 1 AS permissive TO ${database}_reader, ${database}_batch;
CREATE ROW POLICY IF NOT EXISTS ${database}_own_tenant ON ${database}.history_series_by_code
    USING tenant_id = toUUID(getSetting('SQL_tenant_id')) AS restrictive TO ${database}_reader, ${database}_batch;
