-- What the edits of a plan version add to its forecast (issue #431, ADR-0025, 02-data-platform §4.3): one row per
-- edit and series it changes, with the amount for every period of the run. A number of the plan is the forecast plus
-- these. The log of the edits is `planning.adjustments` in PostgreSQL, and this can be made again from it. An edit is
-- one insert of one block, so its rows are there whole or not at all.
CREATE TABLE IF NOT EXISTS ${database}.plan_edits${on_cluster}
(
    tenant_id       UUID,
    plan_version_id UUID,
    seq             UInt32,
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

GRANT SELECT ON ${database}.plan_edits TO ${database}_reader;
GRANT INSERT ON ${database}.plan_edits TO ${database}_batch;

CREATE ROW POLICY IF NOT EXISTS ${database}_rows ON ${database}.plan_edits
    USING 1 AS permissive TO ${database}_reader, ${database}_batch;
CREATE ROW POLICY IF NOT EXISTS ${database}_own_tenant ON ${database}.plan_edits
    USING tenant_id = toUUID(getSetting('SQL_tenant_id')) AS restrictive TO ${database}_reader, ${database}_batch;
