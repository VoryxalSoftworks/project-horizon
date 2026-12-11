import asyncio
import io
import uuid
from datetime import date

import pyarrow as pa
import pytest

from horizon.core.lake import CLASS_TAG, DataClass, InvalidLakePath, LakeLayout, TenantLake, file_key
from horizon.core.platform.object_storage import ObjectStorage
from horizon.core.tenancy import TenantContext

TENANT = TenantContext(uuid.UUID("0190a0a0-0000-7000-8000-000000000001"))
ID = uuid.UUID("0190a0a0-0000-7000-8000-0000000000aa")


def test_every_prefix_starts_with_the_tenant() -> None:
    layout = LakeLayout(TENANT)
    prefixes = [
        layout.uploads(ID),
        layout.raw("demand_history", date(2026, 12, 11), ID),
        layout.curated("demand_history", ID),
        layout.features(ID, ID),
        layout.forecast_run(ID),
        layout.exports(ID),
    ]
    for prefix in prefixes:
        assert prefix.key.startswith(f"tenant={TENANT.tenant_id}/{prefix.data_class.value}/")
        assert prefix.key.endswith("/")
    assert {p.data_class for p in prefixes} == set(DataClass)


def test_raw_layout_matches_the_data_platform_doc() -> None:
    prefix = LakeLayout(TENANT).raw("demand_history", date(2026, 12, 11), ID)
    assert prefix.key == f"tenant={TENANT.tenant_id}/raw/demand_history/ingest_date=2026-12-11/batch={ID}/"
    assert prefix.dataset == "demand_history"


def test_raw_and_curated_take_canonical_datasets_only() -> None:
    with pytest.raises(InvalidLakePath):
        LakeLayout(TENANT).raw("../tenant=other", date(2026, 12, 11), ID)
    with pytest.raises(InvalidLakePath):
        LakeLayout(TENANT).curated("not_a_contract", ID)


@pytest.mark.parametrize("name", ["", "../x", "a/b", "..", ".hidden", "a\\b", "x" * 200, "a b"])
def test_file_names_cannot_leave_their_prefix(name: str) -> None:
    with pytest.raises(InvalidLakePath):
        file_key(LakeLayout(TENANT).uploads(ID), name)


class MemoryStorage(ObjectStorage):
    def __init__(self) -> None:
        self.bucket = "memory"
        self.objects: dict[str, tuple[bytes, dict[str, str]]] = {}

    async def put(self, key: str, body: io.BufferedIOBase | io.BytesIO, *, tags, content_type: str) -> None:  # type: ignore[override]
        self.objects[key] = (body.read(), dict(tags))

    async def get(self, key: str) -> bytes:
        return self.objects[key][0]

    async def keys(self, prefix: str) -> list[str]:
        return sorted(k for k in self.objects if k.startswith(prefix))


def test_a_dataset_prefix_takes_only_its_contract() -> None:
    lake = TenantLake(MemoryStorage(), TENANT)
    other = pa.table({"x": [1]}, schema=pa.schema([pa.field("x", pa.int64())], metadata={b"horizon.contract": b"item"}))
    with pytest.raises(InvalidLakePath):
        asyncio.run(lake.write_table(lake.layout.raw("demand_history", date(2026, 12, 11), ID), other))


def test_tables_split_into_parts_and_read_back(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("horizon.core.lake.PART_ROWS", 4)
    storage = MemoryStorage()
    lake = TenantLake(storage, TENANT)
    table = pa.table({"n": list(range(10))})
    prefix = lake.layout.features(ID, ID)

    keys = asyncio.run(lake.write_table(prefix, table))

    assert [k.rsplit("/", 1)[1] for k in keys] == ["part-00000.parquet", "part-00001.parquet", "part-00002.parquet"]
    assert all(storage.objects[k][1] == {CLASS_TAG: "features"} for k in keys)
    assert asyncio.run(lake.read_table(prefix)).equals(table)


def test_another_tenants_lake_does_not_see_the_objects() -> None:
    storage = MemoryStorage()
    mine = TenantLake(storage, TENANT)
    asyncio.run(mine.write_table(mine.layout.features(ID, ID), pa.table({"n": [1]})))
    theirs = TenantLake(storage, TenantContext(uuid.uuid4()))

    with pytest.raises(InvalidLakePath):  # no parts under their own prefix
        asyncio.run(theirs.read_table(theirs.layout.features(ID, ID)))
