"""An ERP-style extract for exercising the upload workflow, and the truth file that grades it.

The extract imitates TOTVS Protheus tables (one file per entity, Protheus column names): SB1 products,
SM0 branches, SA1 customers, SD2, here a per-period sales extract, and SB2 stock balances, here one
opening balance per period. Periods missing from the extract
have no SD2 row, recorded zeros have a row with quantity 0, and stockout periods carry the censored
quantity. The truth file holds every series-period with its true demand and state.
"""

from __future__ import annotations

from typing import Any

import numpy as np
import pyarrow as pa

from horizon.synthetic.canonical import series_keys, typed_schema
from horizon.synthetic.demand import CENSORED, CLASSES, INACTIVE, MISSING, OBSERVED, RECORDED_ZERO, STATES, Block
from horizon.synthetic.hierarchies import MasterData
from horizon.synthetic.inventory import Inventory
from horizon.synthetic.periods import Calendar

STORE = "01"  # Protheus customer store (A1_LOJA): one per customer here
WAREHOUSE = "01"  # Protheus warehouse (B2_LOCAL): one per branch here

SALES_SCHEMA = typed_schema(
    [
        pa.field("D2_FILIAL", pa.string()),
        pa.field("D2_COD", pa.string()),
        pa.field("D2_CLIENTE", pa.string()),
        pa.field("D2_LOJA", pa.string()),
        pa.field("D2_XCANAL", pa.string()),  # custom field: Protheus has no standard sales channel column
        pa.field("D2_EMISSAO", pa.string()),  # YYYYMMDD, as Protheus stores dates
        pa.field("D2_QUANT", pa.int64()),
        pa.field("D2_PRCVEN", pa.float64()),
        pa.field("D2_TOTAL", pa.float64()),
    ]
)

# SB2 holds the current balance only; a history needs one extract per period, dated in a custom field.
STOCK_SCHEMA = typed_schema(
    [
        pa.field("B2_FILIAL", pa.string()),
        pa.field("B2_COD", pa.string()),
        pa.field("B2_LOCAL", pa.string()),
        pa.field("B2_XDATA", pa.string()),  # custom field: extract date, YYYYMMDD
        pa.field("B2_QATU", pa.int64()),  # on hand
        pa.field("B2_SALPEDI", pa.int64()),  # on purchase orders: in transit
        pa.field("B2_RESERVA", pa.int64()),  # reserved: allocated
        pa.field("B2_XBLOQ", pa.int64()),  # custom field: blocked (quality hold)
    ]
)

TRUTH_SCHEMA = typed_schema(
    [
        pa.field("period_start", pa.date32()),
        pa.field("item_code", pa.string()),
        pa.field("location_code", pa.string()),
        pa.field("customer_code", pa.string()),
        pa.field("channel_code", pa.string()),
        pa.field("truth_state", pa.string()),
        pa.field("true_demand", pa.int64()),
        pa.field("recorded_quantity", pa.int64()),  # null when the extract has no row
        pa.field("demand_class", pa.string()),
        pa.field("promotion", pa.bool_()),
        pa.field("holiday", pa.bool_()),
    ]
)

IN_EXTRACT = (OBSERVED, RECORDED_ZERO, CENSORED)


def master_tables(master: MasterData) -> dict[str, pa.Table]:
    items, locations, customers = master.items, master.locations, master.customers
    return {
        "SB1": pa.table(
            {
                "B1_COD": items.codes,
                "B1_DESC": items.descriptions,
                "B1_UM": items.uoms,
                "B1_GRUPO": items.parent_codes,
                "B1_PRV1": items.unit_price,
            }
        ),
        "SM0": pa.table(
            {
                "M0_CODFIL": locations.codes,
                "M0_FILIAL": locations.names,
                "M0_CIDENT": locations.cities,
                "M0_ESTENT": locations.states,
            }
        ),
        "SA1": pa.table(
            {
                "A1_COD": customers.codes,
                "A1_LOJA": [STORE] * len(customers.codes),
                "A1_NOME": customers.names,
                "A1_EST": customers.states,
                "A1_SATIV1": customers.segments,
            }
        ),
    }


def sales_table(block: Block, master: MasterData, calendar: Calendar) -> pa.Table:
    keep = np.isin(block.state, IN_EXTRACT).ravel()
    periods = len(calendar.starts)
    keys = series_keys(block, master)
    price = master.items.unit_price[master.series_item[block.first_series : block.first_series + block.size]]
    dates = np.array([d.strftime("%Y%m%d") for d in calendar.starts], dtype=object)
    quantity = block.recorded.ravel()[keep]
    unit_price = np.repeat(price, periods)[keep]
    rows = int(keep.sum())
    return pa.Table.from_pydict(
        {
            "D2_FILIAL": pa.array(np.repeat(keys["location_code"], periods)[keep], pa.string()),
            "D2_COD": pa.array(np.repeat(keys["item_code"], periods)[keep], pa.string()),
            "D2_CLIENTE": pa.array(np.repeat(keys["customer_code"], periods)[keep], pa.string()),
            "D2_LOJA": pa.array(np.full(rows, STORE, dtype=object), pa.string()),
            "D2_XCANAL": pa.array(np.repeat(keys["channel_code"], periods)[keep], pa.string()),
            "D2_EMISSAO": pa.array(np.tile(dates, block.size)[keep], pa.string()),
            "D2_QUANT": pa.array(quantity, pa.int64()),
            "D2_PRCVEN": pa.array(unit_price, pa.float64()),
            "D2_TOTAL": pa.array(np.round(quantity * unit_price, 2), pa.float64()),
        },
        schema=SALES_SCHEMA,
    )


def truth_table(block: Block, master: MasterData, calendar: Calendar) -> pa.Table:
    periods = len(calendar.starts)
    state = block.state.ravel()
    no_row = (state == INACTIVE) | (state == MISSING)
    columns: dict[str, pa.Array[Any]] = {
        "period_start": pa.array(np.tile(np.array(calendar.starts, dtype="datetime64[D]"), block.size)),
    }
    for name, codes in series_keys(block, master).items():
        columns[name] = pa.array(np.repeat(codes, periods), pa.string())
    columns["truth_state"] = pa.array(np.array(STATES, dtype=object)[state], pa.string())
    columns["true_demand"] = pa.array(block.true_demand.ravel(), pa.int64())
    columns["recorded_quantity"] = pa.array(block.recorded.ravel(), pa.int64(), mask=no_row)
    columns["demand_class"] = pa.array(
        np.repeat(np.array(CLASSES, dtype=object)[block.demand_class], periods), pa.string()
    )
    columns["promotion"] = pa.array(block.promotion.ravel(), pa.bool_())
    columns["holiday"] = pa.array(np.tile(calendar.holiday_days > 0, block.size), pa.bool_())
    return pa.Table.from_pydict(columns, schema=TRUTH_SCHEMA)


def stock_table(inventory: Inventory, master: MasterData, calendar: Calendar) -> pa.Table:
    """SB2 rows: the same balances as canonical inventory_snapshot, with Protheus columns."""
    keep = inventory.active.ravel()
    periods = len(calendar.starts)
    dates = np.array([d.strftime("%Y%m%d") for d in calendar.starts], dtype=object)
    rows = int(keep.sum())
    return pa.Table.from_pydict(
        {
            "B2_FILIAL": pa.array(np.repeat(master.location_codes[inventory.location], periods)[keep], pa.string()),
            "B2_COD": pa.array(np.repeat(master.item_codes[inventory.item], periods)[keep], pa.string()),
            "B2_LOCAL": pa.array(np.full(rows, WAREHOUSE, dtype=object), pa.string()),
            "B2_XDATA": pa.array(np.tile(dates, inventory.item.size)[keep], pa.string()),
            "B2_QATU": pa.array(inventory.on_hand.ravel()[keep], pa.int64()),
            "B2_SALPEDI": pa.array(inventory.in_transit.ravel()[keep], pa.int64()),
            "B2_RESERVA": pa.array(inventory.allocated.ravel()[keep], pa.int64()),
            "B2_XBLOQ": pa.array(inventory.blocked.ravel()[keep], pa.int64()),
        },
        schema=STOCK_SCHEMA,
    )
