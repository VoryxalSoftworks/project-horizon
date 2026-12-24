-- The errors of a run's backtest by series (issue #401, 04-forecasting-engine §9): the range of any group of series
-- comes from their sums, `sumForEach(errors)`, over the group. One row per run × series, from the run's
-- `forecast_errors` table in the lake. `errors` has one value per rolling origin and lag, in that order, the same for
-- every series of a run.
CREATE TABLE IF NOT EXISTS ${database}.forecast_errors${on_cluster}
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
ORDER BY (tenant_id, run_id, series_id)
SETTINGS non_replicated_deduplication_window = 10000;

GRANT SELECT ON ${database}.forecast_errors TO ${database}_reader;
GRANT INSERT ON ${database}.forecast_errors TO ${database}_batch;
GRANT ALTER DELETE ON ${database}.forecast_errors TO ${database}_retention;

CREATE ROW POLICY IF NOT EXISTS ${database}_rows ON ${database}.forecast_errors
    USING 1 AS permissive TO ${database}_reader, ${database}_batch;
CREATE ROW POLICY IF NOT EXISTS ${database}_own_tenant ON ${database}.forecast_errors
    USING tenant_id = toUUID(getSetting('SQL_tenant_id')) AS restrictive TO ${database}_reader, ${database}_batch;
