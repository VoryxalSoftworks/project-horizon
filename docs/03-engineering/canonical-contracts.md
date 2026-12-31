# Canonical contracts

Every connector maps its source into these datasets, and everything after ingestion reads only them ([domain model §2](../01-architecture/01-domain-model.md#2-canonical-data-model)). The code is the definition: `horizon.core.canonical.contracts`, checked by `horizon.core.canonical.validation`. A test fails when this page and the code differ.

## Rules for every dataset

- **Files** are Parquet. Their schema metadata names the contract: `horizon.contract` and `horizon.contract_version`.
- **Columns** have exactly the listed names and types. A required column may not be null. An optional column may be left out, and is then all null. An unknown column is rejected, never dropped, so nothing is lost on the way in.
- **Numbers** are finite: NaN and infinity are rejected, never read as a value. **Text** that is present is not empty or only whitespace; a missing value is null.
- **Codes** (marked *code*) are 1 to 64 characters with no surrounding whitespace and no NUL character. Codes are the business keys. They never contain names or values.
- **Formats:** a column with a format (for example the IBGE municipality code) is rejected when a value does not match it (`bad_format`).
- **Validation reports** give the rule, the column, how many rows break it and the first 10 row numbers. They never give values, which are the tenant's data.

## Versions

- Within a version, the only change allowed is a new optional column.
- Anything else, such as a new required column, a type change, a rename or a removal, is a new version. Readers accept the old version until every writer has moved (expand → contract).
- `tests/core/canonical/test_contracts.py` pins every column of version 1.

## Grain and observation states

A fact dataset declares its **grain** with each upload: the keys of one row, and the bucket of its period. The bucket is `day`, `week` (ISO, starting on Monday) or `month`. For example, item × location × week is `Grain(frozenset({"item_code", "location_code"}), "week")`.

The validator rejects:
- a row missing a grain key;
- a row with a key outside the grain;
- a period that does not start a bucket;
- a duplicate at the grain.

Large uploads are validated one period partition at a time. The grain includes the period, so a duplicate can only be inside one partition.

Each series-period of `demand_history` is in exactly one state ([domain model §4.1](../01-architecture/01-domain-model.md#41-grain-and-observation-states)):

| State | Row | `quantity` |
|---|---|---|
| `observed` | present | required; a recorded zero is `0` |
| `censored` | present | required: the quantity recorded while a stockout constrained it |
| `missing` | absent, or present with this state | null, with `value` null too |

A missing period is never zero. A `missing` row with a quantity is rejected, and so is a recorded row without one.

## Master data in PostgreSQL

The `catalog` module stores the master datasets in the `catalog` schema (`catalog.api.load_master_data`, `read_master_data`).

- **Entities** (items, locations, customers, channels) are upserted by code. An entity's `id` never changes. A row whose values did not change is not rewritten, so a repeated load writes nothing and `updated_at` is the time of the last real change. Entities are never deleted. A load inserts new codes and updates the codes it sends; codes it leaves out stay as they are. `attributes` is stored as JSON (`jsonb`): keys come back sorted, and an empty object reads back as null.
- **Item-locations and unit conversions** are loaded from an upload only (`replace_item_locations_in`, `replace_unit_conversions_in`), each into one table of versions, `catalog.item_locations` and `catalog.unit_conversions` ([data platform §2.5](../01-architecture/02-data-platform.md)). The worker inserts and reads them; the API has no grant.
- **Hierarchies:** each load that changes a hierarchy makes a new, immutable version, with its levels, nodes and leaves. A load whose tree equals the latest version (same SHA-256 of its sorted rows) keeps that version. Every leaf must name an entity the tenant has, in this load or an earlier one.
- **Bulk writes:** each statement writes up to 10,000 rows from column arrays (`unnest`). Inside a hierarchy version, parents, levels and leaf nodes are checked by the loader before the insert (`check_hierarchy`), not by per-row foreign keys. On rows filled in the same transaction, the planner has no statistics, and a per-row key lookup scans the table. Measured on the local stack: 1,000,000 items with their product hierarchy load in about 30 s, reload unchanged in about 12 s and read back in about 7 s.
- **Grants:**
  - the worker and the API insert and update entities, and insert their history and hierarchy versions;
  - no runtime role can delete, or change a history row or a hierarchy version.
- **Keys and foreign keys** include `tenant_id`, so no row can point at another tenant's row.
- **Database errors** come back as `MasterDataRejected` with the SQLSTATE only, because the driver's message can quote the failing row.

The facts go to the lake ([data platform §3](../01-architecture/02-data-platform.md#3-lake-layout)).

## Master datasets

### `items` v1

Sellable items (SKUs).

Business key: `item_code`, unique in an upload.

| Column | Type | Required | Notes |
|---|---|---|---|
| `item_code` | string | yes | The item's code in the source system (code) |
| `description` | string | yes | Name or description |
| `uom` | string | yes | Unit of measure of quantities, for example UN, CX, KG (code) |
| `unit_cost` | float64 | no | Cost of one unit, in the tenant's currency (0 or more) |
| `unit_price` | float64 | no | List price of one unit, in the tenant's currency (0 or more) |
| `lifecycle_status` | string | yes | Whether the item is still sold: `active`, `discontinued` |
| `launch_date` | date | no | First day the item is sold |
| `end_date` | date | no | Last day the item is sold |
| `attributes` | string | no | A JSON object of further attributes; checked when loaded |

### `locations` v1

Where demand is fulfilled or stock is held.

Business key: `location_code`, unique in an upload.

| Column | Type | Required | Notes |
|---|---|---|---|
| `location_code` | string | yes | The location's code in the source system (code) |
| `name` | string | yes | Name |
| `location_type` | string | yes | Kind of location: `plant`, `dc`, `store`, `virtual` |
| `region` | string | no | Region |
| `attributes` | string | no | A JSON object of further attributes; checked when loaded |
| `state` | string | no | Brazilian state (UF, for example `SP`), for its state holidays |
| `municipality_code` | string | no | IBGE code of the municipality, 7 digits, for its municipal holidays. Its first two digits are the state's: a code outside the row's `state` is rejected (`state_mismatch`) |

### `customers` v1

Customers, for tenants that forecast by customer.

Business key: `customer_code`, unique in an upload.

| Column | Type | Required | Notes |
|---|---|---|---|
| `customer_code` | string | yes | The customer's code in the source system (code) |
| `name` | string | yes | Name |
| `segment` | string | no | Segment |
| `region` | string | no | Region |
| `attributes` | string | no | A JSON object of further attributes; checked when loaded |

### `channels` v1

Sales channels.

Business key: `channel_code`, unique in an upload.

| Column | Type | Required | Notes |
|---|---|---|---|
| `channel_code` | string | yes | The channel's code (code) |
| `name` | string | yes | Name |
| `attributes` | string | no | A JSON object of further attributes; checked when loaded |

### `item_locations` v1

How an item is replenished at a location.

Business key: `item_code` and `location_code`, unique in an upload. Both name other master data, so their codes are checked as those of a fact ([data platform §2.2](../01-architecture/02-data-platform.md#22-data-quality-rules)). An empty value is not zero: a forecast run takes the tenant's default for it.

| Column | Type | Required | Notes |
|---|---|---|---|
| `item_code` | string | yes | Item (code) |
| `location_code` | string | yes | Location (code) |
| `lead_time_days` | float64 | no | Days from an order to its receipt (0 to 3650) |
| `lead_time_deviation_days` | float64 | no | Standard deviation of the lead time, in days (0 to 3650) |
| `review_days` | float64 | no | Days between two orders (0 to 3650) |
| `minimum_order_quantity` | float64 | no | Smallest quantity of an order (0 or more) |
| `lot_multiple` | float64 | no | An order is a whole number of lots of this quantity (1e-06 or more) |
| `source_location_code` | string | no | The location that supplies the item, where it is not the supply network's; its own code for a supplier (code) |

### `unit_conversions` v1

How much of one unit makes another, by item. The limits of the supply network are counted with it ([inventory §6](../01-architecture/06-inventory-optimization.md#6-replenishment-suggestions-p2)).

Business key: `item_code`, `from_uom` and `to_uom`, unique in an upload. `item_code` is checked as that of a fact. Units are compared as they are written: `KG` and `kg` are two. An item needs a row between its own `uom` and the unit, in either direction; rows are not chained.

| Column | Type | Required | Notes |
|---|---|---|---|
| `item_code` | string | yes | Item (code) |
| `from_uom` | string | yes | Unit of measure, for example PAL (code) |
| `to_uom` | string | yes | The other unit, for example UN (code) |
| `factor` | float64 | yes | How many `to_uom` one `from_uom` is, for example 480 (1e-09 to 1e+09) |

### `hierarchy_levels` v1

The levels of each hierarchy, 1 (the item, location, customer or channel itself) to 8.

Business key: `hierarchy` × `level`, unique in an upload.

| Column | Type | Required | Notes |
|---|---|---|---|
| `hierarchy` | string | yes | Which hierarchy: `product`, `location`, `customer`, `channel` |
| `level` | int64 | yes | 1 is the leaf level (1 to 8) |
| `level_name` | string | yes | Name of the level, for example brand |

### `hierarchy_nodes` v1

The nodes above the leaves; each has a parent one level up, except at the top level.

Business key: `hierarchy` × `node_code`, unique in an upload.

| Column | Type | Required | Notes |
|---|---|---|---|
| `hierarchy` | string | yes | Which hierarchy: `product`, `location`, `customer`, `channel` |
| `level` | int64 | yes | 2 to 8 (2 to 8) |
| `node_code` | string | yes | The node's code, unique within the hierarchy (code) |
| `node_name` | string | yes | Name |
| `parent_code` | string | no | The node one level up; empty at the top level (code) |

### `hierarchy_leaves` v1

Which level-2 node each item, location, customer or channel belongs to.

Business key: `hierarchy` × `member_code`, unique in an upload.

| Column | Type | Required | Notes |
|---|---|---|---|
| `hierarchy` | string | yes | Which hierarchy: `product`, `location`, `customer`, `channel` |
| `member_code` | string | yes | The item, location, customer or channel code (code) |
| `node_code` | string | yes | Its level-2 node (code) |

## Fact datasets

### `demand_history` v1

Demand per period at a declared grain. A period with no row is missing, never zero.

Grain: `period_start` plus any of `item_code`, `location_code`, `customer_code`, `channel_code`, `demand_type`; every grain has `item_code`.

| Column | Type | Required | Notes |
|---|---|---|---|
| `period_start` | date | yes | First day of the period |
| `item_code` | string | no | Item; in every grain (code) |
| `location_code` | string | no | Location, when the grain has it (code) |
| `customer_code` | string | no | Customer, when the grain has it (code) |
| `channel_code` | string | no | Channel, when the grain has it (code) |
| `demand_type` | string | no | Which signal is demand, when the grain has it: `order`, `shipment`, `invoice`, `pos` |
| `quantity` | float64 | no | Recorded quantity in the item's unit; null only when missing |
| `value` | float64 | no | Recorded value in the tenant's currency; null when missing |
| `observation_state` | string | yes | observed, censored (by a stockout) or missing: `observed`, `censored`, `missing` |

### `inventory_snapshot` v1

Stock of an item at a location at the start of a period.

Grain: `snapshot_date` plus any of `item_code`, `location_code`; every grain has `item_code`, `location_code`.

| Column | Type | Required | Notes |
|---|---|---|---|
| `snapshot_date` | date | yes | Day of the balance: the first day of the period |
| `item_code` | string | yes | Item (code) |
| `location_code` | string | yes | Location (code) |
| `on_hand` | float64 | yes | Physical stock |
| `in_transit` | float64 | no | On its way to the location |
| `allocated` | float64 | no | Reserved for orders |
| `blocked` | float64 | no | Held, for example by quality |
| `on_order` | float64 | no | Ordered from suppliers or from another location, neither received nor in transit |
