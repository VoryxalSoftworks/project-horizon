-- Serving projections (02-data-platform §4.2): copies of what PostgreSQL and the lake already hold, for
-- interactive queries. Every table starts its key with tenant_id and refuses, on insert, a row of a tenant other
-- than the inserting user's (its CONST setting SQL_tenant_id): a batch user writes only its own tenant.
-- One node: MergeTree. On the cluster (#90) these become Replicated* tables, created ON CLUSTER.

-- A forecast run's forecast: one row per run × series × period, from the run's `forecast` table in the lake.
-- `source` is the lake part the rows came from, so a load sends no part twice.
CREATE TABLE IF NOT EXISTS ${database}.forecast${on_cluster}
(
    tenant_id       UUID,
    run_id          UUID,
    run_date        Date,                      -- the run's creation day: partitions only
    source          LowCardinality(String),    -- the SHA-256 of the lake part
    series_id       UInt64,                    -- cityHash64 of the grain's keys, '' where the grain has none
    item_code       String,
    location_code   String,
    customer_code   String,
    channel_code    String,
    demand_type     LowCardinality(String),
    period_start    Date,
    lag             UInt16,
    model           LowCardinality(String),
    forecast        Float64,
    quantile_levels Array(Float64),            -- the run's quantiles, in the order of `quantiles`
    quantiles       Array(Float64),
    CONSTRAINT own_tenant CHECK tenant_id = toUUID(getSetting('SQL_tenant_id'))
)
ENGINE = ${Replicated}MergeTree
PARTITION BY toYYYYMM(run_date)
ORDER BY (tenant_id, run_id, series_id, period_start)
SETTINGS non_replicated_deduplication_window = 10000;

-- Demand history, per file of a snapshot: a file holds one month and is shared by every later snapshot that
-- kept the month, so a month is projected once, not once per snapshot. `source` is the file's SHA-256.
CREATE TABLE IF NOT EXISTS ${database}.demand_history${on_cluster}
(
    tenant_id         UUID,
    source            String,
    series_id         UInt64,
    item_code         String,
    location_code     String,
    customer_code     String,
    channel_code      String,
    demand_type       LowCardinality(String),
    period_start      Date,
    quantity          Nullable(Float64),
    value             Nullable(Float64),
    observation_state LowCardinality(String),
    CONSTRAINT own_tenant CHECK tenant_id = toUUID(getSetting('SQL_tenant_id'))
)
ENGINE = ${Replicated}MergeTree
PARTITION BY toYYYYMM(period_start)
ORDER BY (tenant_id, source, series_id, period_start)
SETTINGS non_replicated_deduplication_window = 10000;

-- The files of each projected snapshot: a snapshot's history is `demand_history` WHERE source IN its files.
-- ReplacingMergeTree: a file listed twice is still one file, and IN does not count it twice anyway.
CREATE TABLE IF NOT EXISTS ${database}.snapshot_files${on_cluster}
(
    tenant_id   UUID,
    snapshot_id UUID,
    source      String,
    CONSTRAINT own_tenant CHECK tenant_id = toUUID(getSetting('SQL_tenant_id'))
)
ENGINE = ${Replicated}ReplacingMergeTree
ORDER BY (tenant_id, snapshot_id, source);
