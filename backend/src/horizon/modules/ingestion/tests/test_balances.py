"""The columns of a balance that a lake file may lack."""

import pyarrow as pa

from horizon.modules.ingestion.application.balances import _selected


def test_a_file_written_before_a_column_existed_is_loaded_without_it() -> None:
    amounts = ["on_hand", "in_transit", "allocated", "blocked"]
    names = ["snapshot_date", "item_code", "location_code", *amounts]
    before = pa.schema([(name, pa.string()) for name in names])
    assert _selected(before) == ", ".join([*names, "NULL AS on_order"])
    assert _selected(before.append(pa.field("on_order", pa.string()))) == ", ".join([*names, "on_order"])
