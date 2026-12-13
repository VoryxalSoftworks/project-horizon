import pyarrow as pa

from horizon.modules.catalog import api


def test_well_formed_attributes_are_not_refused() -> None:
    rows = pa.table({"attributes": ['{"a": 1}', None, "{}"]})
    assert api.refused_attributes(rows) == api.RefusedRows(0, ())


def test_a_dataset_without_attributes_is_not_refused() -> None:
    assert api.refused_attributes(pa.table({"item_code": ["A"]})) == api.RefusedRows(0, ())


def test_refused_attributes_are_counted_in_file_order_without_values() -> None:
    values = ["[1]", "{}", "7", "{bad", '{"x": NaN}', '{"x": "\\u0000"}', *["[]"] * 10]
    refused = api.refused_attributes(pa.table({"attributes": values}))
    assert refused.rows == 15
    assert refused.first_rows == (0, 2, 3, 4, 5, 6, 7, 8, 9, 10)  # the first ten
