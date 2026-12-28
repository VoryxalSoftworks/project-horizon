-- What a tenant ordered from its suppliers and has neither received nor in transit (issue #46, 06-inventory-optimization
-- §6): the optional column `on_order` of the contract `inventory_snapshot`. Null when the file does not say.
ALTER TABLE ${database}.inventory_balances${on_cluster} ADD COLUMN IF NOT EXISTS on_order Nullable(Float64);
