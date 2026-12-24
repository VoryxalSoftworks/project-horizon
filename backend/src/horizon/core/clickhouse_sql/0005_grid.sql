-- What the planning grid reads (issue #414, 02-data-platform §4.3): one row per series, so a query of any level
-- reads as many rows as the run has series, not series × periods.

-- The forecast of a run that a plan is built on: one row per run × series, from the run's `forecast` table in the
-- lake. `forecast` holds the point forecasts by lag, 0 where the row's part has none: a series cut by the end of a
-- lake part has two rows, and `sumForEach` adds them up right. `first_lag` = 1 marks one row per series.
CREATE TABLE IF NOT EXISTS ${database}.forecast_series${on_cluster}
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
ORDER BY (tenant_id, run_id, series_id)
SETTINGS non_replicated_deduplication_window = 10000;

-- The members of a hierarchy version (items, locations, customers or channels) and the node each is under at every
-- level: `nodes[1]` is its node of level 2, the last one that of the top. A version never changes, so it is loaded
-- once and shared by the plans that use it.
CREATE TABLE IF NOT EXISTS ${database}.hierarchy_members${on_cluster}
(
    tenant_id            UUID,
    hierarchy_version_id UUID,
    member_code          String,
    nodes                Array(String),
    CONSTRAINT own_tenant CHECK tenant_id = toUUID(getSetting('SQL_tenant_id'))
)
ENGINE = ${Replicated}MergeTree
ORDER BY (tenant_id, hierarchy_version_id, member_code)
SETTINGS non_replicated_deduplication_window = 10000;

GRANT SELECT ON ${database}.forecast_series TO ${database}_reader;
GRANT SELECT ON ${database}.hierarchy_members TO ${database}_reader;
GRANT INSERT ON ${database}.forecast_series TO ${database}_batch;
GRANT INSERT ON ${database}.hierarchy_members TO ${database}_batch;

CREATE ROW POLICY IF NOT EXISTS ${database}_rows ON ${database}.forecast_series
    USING 1 AS permissive TO ${database}_reader, ${database}_batch;
CREATE ROW POLICY IF NOT EXISTS ${database}_own_tenant ON ${database}.forecast_series
    USING tenant_id = toUUID(getSetting('SQL_tenant_id')) AS restrictive TO ${database}_reader, ${database}_batch;
CREATE ROW POLICY IF NOT EXISTS ${database}_rows ON ${database}.hierarchy_members
    USING 1 AS permissive TO ${database}_reader, ${database}_batch;
CREATE ROW POLICY IF NOT EXISTS ${database}_own_tenant ON ${database}.hierarchy_members
    USING tenant_id = toUUID(getSetting('SQL_tenant_id')) AS restrictive TO ${database}_reader, ${database}_batch;
