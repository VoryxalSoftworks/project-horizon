-- The stock balances that a run's inventory policies are compared with (issue #489, 06-inventory-optimization §9): of
-- each inventory snapshot, the rows of its last day, from its files in the lake. The names are those of the contract
-- `inventory_snapshot`.
CREATE TABLE IF NOT EXISTS ${database}.inventory_balances${on_cluster}
(
    tenant_id     UUID,
    snapshot_id   UUID,
    snapshot_date Date,                    -- the snapshot's last day
    source        LowCardinality(String),  -- the SHA-256 of the lake file
    item_code     String,
    location_code String,
    on_hand       Float64,
    in_transit    Nullable(Float64),
    allocated     Nullable(Float64),
    blocked       Nullable(Float64),
    CONSTRAINT own_tenant CHECK tenant_id = toUUID(getSetting('SQL_tenant_id'))
)
ENGINE = ${Replicated}MergeTree
PARTITION BY toYYYYMM(snapshot_date)
ORDER BY (tenant_id, snapshot_id, item_code, location_code)
SETTINGS non_replicated_deduplication_window = 10000;

-- The snapshots whose balances are all there: a snapshot is listed after its rows were counted, and unlisted before
-- they are deleted, so a reader never takes part of one. ReplacingMergeTree: listed twice is still once.
CREATE TABLE IF NOT EXISTS ${database}.inventory_balance_snapshots${on_cluster}
(
    tenant_id     UUID,
    snapshot_id   UUID,
    snapshot_date Date,
    bucket        LowCardinality(String),  -- of the snapshot's grain: day, week or month
    created_at    DateTime64(6, 'UTC'),    -- when the snapshot was committed
    CONSTRAINT own_tenant CHECK tenant_id = toUUID(getSetting('SQL_tenant_id'))
)
ENGINE = ${Replicated}ReplacingMergeTree
ORDER BY (tenant_id, snapshot_id);

GRANT SELECT ON ${database}.inventory_balances TO ${database}_reader;
GRANT SELECT ON ${database}.inventory_balance_snapshots TO ${database}_reader;
GRANT INSERT ON ${database}.inventory_balances TO ${database}_batch;
GRANT INSERT ON ${database}.inventory_balance_snapshots TO ${database}_batch;
GRANT ALTER DELETE ON ${database}.inventory_balances TO ${database}_retention;
GRANT ALTER DELETE ON ${database}.inventory_balance_snapshots TO ${database}_retention;

CREATE ROW POLICY IF NOT EXISTS ${database}_rows ON ${database}.inventory_balances
    USING 1 AS permissive TO ${database}_reader, ${database}_batch;
CREATE ROW POLICY IF NOT EXISTS ${database}_own_tenant ON ${database}.inventory_balances
    USING tenant_id = toUUID(getSetting('SQL_tenant_id')) AS restrictive TO ${database}_reader, ${database}_batch;
CREATE ROW POLICY IF NOT EXISTS ${database}_rows ON ${database}.inventory_balance_snapshots
    USING 1 AS permissive TO ${database}_reader, ${database}_batch;
CREATE ROW POLICY IF NOT EXISTS ${database}_own_tenant ON ${database}.inventory_balance_snapshots
    USING tenant_id = toUUID(getSetting('SQL_tenant_id')) AS restrictive TO ${database}_reader, ${database}_batch;
