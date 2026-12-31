"""What quantities of items are in the unit of a limit (06-inventory-optimization §6, issue #576). Pure: no I/O."""

from __future__ import annotations

from typing import Any

import numpy as np
import numpy.typing as npt
import pyarrow as pa
import pyarrow.compute as pc

from horizon.modules.inventory.application.blocks import number, place_of

_FACTORS: list[pa.Field[pa.DataType]] = [
    pa.field("item_code", pa.string()),
    pa.field("unit", pa.string()),
    pa.field("factor", pa.float64()),
]
NO_FACTORS = pa.schema(_FACTORS).empty_table()


class Units:
    """`factors` says how much of `unit` one of an item's own units is, each pair once. An item and a unit that are not
    there cannot be converted, which is never zero."""

    def __init__(self, factors: pa.Table = NO_FACTORS) -> None:
        self._factors = factors
        self._items = pc.unique(factors.column("item_code").combine_chunks())
        self._names = pc.unique(factors.column("unit").combine_chunks())
        keys = self._keys(factors.column("item_code"), factors.column("unit"))
        order = np.argsort(keys)
        self._known, self._values = keys[order], number(factors, "factor")[order]

    def _keys(self, items: Any, units: Any) -> npt.NDArray[np.int64]:  # noqa: ANN401 - Arrow arrays
        item, unit = place_of(items, self._items), place_of(units, self._names)
        return np.where((item < 0) | (unit < 0), -1, item * len(self._names) + unit)

    def factors(self, items: Any, units: Any) -> npt.NDArray[np.float64]:  # noqa: ANN401 - Arrow arrays
        """For each item and the unit beside it. 1 where the unit is null: the item's own. NaN: no conversion."""
        found = np.full(len(items), np.nan)
        keys = self._keys(items, units)
        if len(self._known):
            at = np.minimum(np.searchsorted(self._known, keys), len(self._known) - 1)
            found = np.where(self._known[at] == keys, self._values[at], np.nan)
        return np.where(np.asarray(pc.is_null(units).to_numpy(zero_copy_only=False), dtype=bool), 1.0, found)

    def of(self, items: pa.Array[Any]) -> pa.Table:
        """The factors of these items."""
        return self._factors.filter(pc.is_in(self._factors.column("item_code"), value_set=items))
