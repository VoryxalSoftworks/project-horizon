-- The inventory policies of a run (issue #455, 06-inventory-optimization §4): one row per item-location, from the run's
-- `inventory_policies` table in the lake, with every number its levels came from. The names are those of the lake.
CREATE TABLE IF NOT EXISTS ${database}.inventory_policies${on_cluster}
(
    tenant_id                 UUID,
    run_id                    UUID,
    run_date                  Date,                    -- the run's creation day: partitions only
    source                    LowCardinality(String),  -- the SHA-256 of the lake part
    item_code                 String,
    location_code             String,                  -- '' when the history has no locations
    demand_type               LowCardinality(String),  -- '' when it has no types
    segment                   LowCardinality(String),
    demand_class              LowCardinality(Nullable(String)),
    service_level             Float64,
    service_level_basis       LowCardinality(String),  -- where a value was set: any text, so a new basis needs no change
    lead_time_days            Nullable(Float64),
    lead_time_basis           LowCardinality(Nullable(String)),
    lead_time_deviation_days  Float64,
    lead_time_deviation_basis LowCardinality(String),
    review_days               Float64,
    review_basis              LowCardinality(String),
    expected_demand           Nullable(Float64),
    lead_time_demand          Nullable(Float64),
    deviation                 Nullable(Float64),
    period_correlation        Float64,
    period_correlation_basis  LowCardinality(String),
    series_correlation        Float64,
    series_correlation_basis  LowCardinality(String),
    method                    LowCardinality(Nullable(String)),
    order_up_to               Nullable(Float64),
    safety_stock              Nullable(Float64),
    reorder_point             Nullable(Float64),
    uncomputed                LowCardinality(Nullable(String)),
    CONSTRAINT own_tenant CHECK tenant_id = toUUID(getSetting('SQL_tenant_id'))
)
ENGINE = ${Replicated}MergeTree
PARTITION BY toYYYYMM(run_date)
ORDER BY (tenant_id, run_id, item_code, location_code, demand_type)
SETTINGS non_replicated_deduplication_window = 10000;

GRANT SELECT ON ${database}.inventory_policies TO ${database}_reader;
GRANT INSERT ON ${database}.inventory_policies TO ${database}_batch;
GRANT ALTER DELETE ON ${database}.inventory_policies TO ${database}_retention;

CREATE ROW POLICY IF NOT EXISTS ${database}_rows ON ${database}.inventory_policies
    USING 1 AS permissive TO ${database}_reader, ${database}_batch;
CREATE ROW POLICY IF NOT EXISTS ${database}_own_tenant ON ${database}.inventory_policies
    USING tenant_id = toUUID(getSetting('SQL_tenant_id')) AS restrictive TO ${database}_reader, ${database}_batch;
