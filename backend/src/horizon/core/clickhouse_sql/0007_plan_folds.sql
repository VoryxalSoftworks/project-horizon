-- The edits of a plan version added up, one row per series, up to an edit (issue #31, ADR-0025, 02-data-platform
-- §4.3): a read takes these and only the later rows of `plan_edits`, which stay. `planning.adjustment_folds` in
-- PostgreSQL says which are whole. A fold is one insert of one block.
CREATE TABLE IF NOT EXISTS ${database}.plan_folds${on_cluster}
(
    tenant_id       UUID,
    plan_version_id UUID,
    seq             UInt32,                    -- of the last edit in it
    series_id       UInt64,                    -- as in `forecast_series`
    item_code       String,
    location_code   String,
    customer_code   String,
    channel_code    String,
    demand_type     LowCardinality(String),
    added           Array(Float64),
    CONSTRAINT own_tenant CHECK tenant_id = toUUID(getSetting('SQL_tenant_id'))
)
ENGINE = ${Replicated}MergeTree
ORDER BY (tenant_id, plan_version_id, seq, series_id)
SETTINGS non_replicated_deduplication_window = 10000;

GRANT SELECT ON ${database}.plan_folds TO ${database}_reader;
GRANT INSERT ON ${database}.plan_folds TO ${database}_batch;

CREATE ROW POLICY IF NOT EXISTS ${database}_rows ON ${database}.plan_folds
    USING 1 AS permissive TO ${database}_reader, ${database}_batch;
CREATE ROW POLICY IF NOT EXISTS ${database}_own_tenant ON ${database}.plan_folds
    USING tenant_id = toUUID(getSetting('SQL_tenant_id')) AS restrictive TO ${database}_reader, ${database}_batch;
