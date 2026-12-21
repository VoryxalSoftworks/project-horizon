import asyncio
import hashlib
import io
import uuid
from datetime import UTC, date, datetime, timedelta

import pyarrow as pa
import pytest

from horizon.core.canonical.contracts import CONTRACTS
from horizon.core.canonical.validation import arrow_schema
from horizon.core.lake import (
    CLASS_TAG,
    MANIFEST,
    DataClass,
    InvalidLakePath,
    LakeLayout,
    LakePrefix,
    TenantLake,
    file_key,
)
from horizon.core.lake_files import LakeFile
from horizon.core.platform.object_storage import ObjectNotFound, ObjectStorage, PresignedGet, PresignedPut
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

    async def get(self, key: str) -> memoryview:
        if key not in self.objects:
            raise ObjectNotFound("memory")
        return memoryview(self.objects[key][0])

    async def exists(self, key: str) -> bool:
        return key in self.objects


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
    assert storage.objects[prefix.key + MANIFEST][1] == {CLASS_TAG: "features"}
    assert asyncio.run(lake.read_table(prefix)).equals(table)


def test_a_finished_table_is_never_rewritten() -> None:
    lake = TenantLake(MemoryStorage(), TENANT)
    prefix = lake.layout.features(ID, ID)
    asyncio.run(lake.write_table(prefix, pa.table({"n": [1]})))

    with pytest.raises(InvalidLakePath):
        asyncio.run(lake.write_table(prefix, pa.table({"n": [2]})))


def test_a_retry_replaces_an_unfinished_write(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("horizon.core.lake.PART_ROWS", 2)
    storage = MemoryStorage()
    lake = TenantLake(storage, TENANT)
    prefix = lake.layout.features(ID, ID)
    asyncio.run(lake.write_table(prefix, pa.table({"n": [0, 1, 2, 3, 4]})))
    del storage.objects[prefix.key + MANIFEST]  # the first attempt died before its manifest

    asyncio.run(lake.write_table(prefix, pa.table({"n": [7, 8]})))  # the retry: fewer parts

    assert asyncio.run(lake.read_table(prefix))["n"].to_pylist() == [7, 8]  # the old parts 1 and 2 are ignored


def test_a_part_replaced_after_the_write_is_detected() -> None:
    storage = MemoryStorage()
    lake = TenantLake(storage, TENANT)
    prefix, other = lake.layout.features(ID, ID), lake.layout.features(ID, uuid.uuid4())
    asyncio.run(lake.write_table(prefix, pa.table({"n": [1, 2, 3]})))
    asyncio.run(lake.write_table(other, pa.table({"n": [1]})))
    storage.objects[prefix.key + "part-00000.parquet"] = storage.objects[other.key + "part-00000.parquet"]

    with pytest.raises(InvalidLakePath):
        asyncio.run(lake.read_table(prefix))


def test_readers_never_see_an_unfinished_write_or_stray_files() -> None:
    storage = MemoryStorage()
    lake = TenantLake(storage, TENANT)
    done, unfinished = lake.layout.features(ID, ID), lake.layout.features(ID, uuid.uuid4())
    asyncio.run(lake.write_table(done, pa.table({"n": [1, 2]})))
    storage.objects[done.key + "part-00009.parquet"] = storage.objects[done.key + "part-00000.parquet"]  # stray
    storage.objects[unfinished.key + "part-00000.parquet"] = storage.objects[done.key + "part-00000.parquet"]

    assert asyncio.run(lake.read_table(done)).num_rows == 2
    with pytest.raises(InvalidLakePath):
        asyncio.run(lake.read_table(unfinished))


def test_a_dataset_prefix_checks_the_contract_version_and_columns() -> None:
    lake = TenantLake(MemoryStorage(), TENANT)
    prefix = lake.layout.raw("demand_history", date(2026, 12, 11), ID)
    schema = arrow_schema(CONTRACTS["demand_history"])
    old_version = schema.with_metadata({**schema.metadata, b"horizon.contract_version": b"0"})
    missing_column = schema.remove(0)

    for wrong in (old_version, missing_column):
        with pytest.raises(InvalidLakePath):
            asyncio.run(lake.write_table(prefix, wrong.empty_table()))
    assert asyncio.run(lake.write_table(prefix, schema.empty_table()))  # an empty table is one schema-only part


@pytest.mark.parametrize(
    ("key", "data_class"),
    [
        (f"tenant={TENANT.tenant_id}/raw/x/", DataClass.EXPORTS),  # the tag would expire raw data in 7 days
        ("tenant=other/raw/x/", DataClass.RAW),
        (f"tenant={TENANT.tenant_id}/raw/../exports/", DataClass.RAW),
        (f"tenant={TENANT.tenant_id}/raw/x", DataClass.RAW),
    ],
)
def test_a_prefix_must_match_its_data_class(key: str, data_class: DataClass) -> None:
    with pytest.raises(InvalidLakePath):
        LakePrefix(key, data_class)


def test_another_tenants_lake_does_not_see_the_objects() -> None:
    storage = MemoryStorage()
    mine = TenantLake(storage, TENANT)
    asyncio.run(mine.write_table(mine.layout.features(ID, ID), pa.table({"n": [1]})))
    theirs = TenantLake(storage, TenantContext(uuid.uuid4()))

    with pytest.raises(InvalidLakePath):  # no parts under their own prefix
        asyncio.run(theirs.read_table(theirs.layout.features(ID, ID)))


def test_listed_files_split_into_parts_and_read_back_in_order(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("horizon.core.lake.PART_ROWS", 4)
    storage = MemoryStorage()
    lake = TenantLake(storage, TENANT)
    prefix = lake.layout.features(ID, ID)

    files = asyncio.run(lake.write_parts(prefix, "2026-01", pa.table({"n": list(range(6))})))

    assert [(f.key.removeprefix(prefix.key), f.rows) for f in files] == [
        ("2026-01-00000.parquet", 4),
        ("2026-01-00001.parquet", 2),
    ]
    assert all(storage.objects[f.key][1] == {CLASS_TAG: "features"} for f in files)
    assert [t["n"].to_pylist() for t in asyncio.run(_read(lake, files))] == [[0, 1, 2, 3], [4, 5]]
    assert asyncio.run(_read(lake, [])) == []
    assert asyncio.run(lake.write_parts(prefix, "empty", pa.table({"n": pa.array([], pa.int64())}))) == []


async def _read(lake: TenantLake, files: list[LakeFile]) -> list[pa.Table]:
    return [table async for table in lake.read_files(files)]


def test_a_listed_file_that_changed_is_refused() -> None:
    storage = MemoryStorage()
    lake = TenantLake(storage, TENANT)
    prefix = lake.layout.features(ID, ID)
    (first,) = asyncio.run(lake.write_parts(prefix, "a", pa.table({"n": [1, 2]})))
    (other,) = asyncio.run(lake.write_parts(prefix, "b", pa.table({"n": [1, 3]})))  # as many rows
    storage.objects[first.key] = storage.objects[other.key]

    with pytest.raises(InvalidLakePath, match="listed"):
        asyncio.run(_read(lake, [first]))


def test_listed_files_stay_in_their_tenants_lake_and_contract() -> None:
    storage = MemoryStorage()
    mine, theirs = TenantLake(storage, TENANT), TenantLake(storage, TenantContext(uuid.uuid4()))
    files = asyncio.run(mine.write_parts(mine.layout.features(ID, ID), "a", pa.table({"n": [1]})))

    with pytest.raises(InvalidLakePath, match="tenant"):
        asyncio.run(_read(theirs, files))
    with pytest.raises(InvalidLakePath, match="canonical"):
        asyncio.run(mine.write_parts(mine.layout.curated("demand_history", ID), "a", pa.table({"n": [1]})))


class SigningStorage(MemoryStorage):
    def __init__(self) -> None:
        super().__init__()
        self.signed: list[tuple[str, int, dict[str, str]]] = []

    def presign_put(
        self, key: str, *, content_type: str, content_length: int, tags, expires: timedelta
    ) -> PresignedPut:  # type: ignore[override]
        self.signed.append((key, content_length, dict(tags)))
        return PresignedPut(url=f"https://store/{key}", headers={}, expires_at=datetime.now(UTC) + expires)

    def presign_get(self, key: str, *, filename: str, expires: timedelta) -> PresignedGet:  # type: ignore[override]
        self.signed.append((key, 0, {"filename": filename}))
        return PresignedGet(url=f"https://store/{key}", expires_at=datetime.now(UTC) + expires)


def test_a_download_url_names_one_file_in_the_tenants_exports() -> None:
    storage = SigningStorage()

    TenantLake(storage, TENANT).presign_download(ID, "forecast.csv", expires=timedelta(seconds=60))

    assert storage.signed == [(f"tenant={TENANT.tenant_id}/exports/{ID}/forecast.csv", 0, {"filename": "forecast.csv"})]


@pytest.mark.parametrize("name", ["../raw/x.parquet", "a/b.csv", ".."])
def test_a_download_url_cannot_leave_its_prefix(name: str) -> None:
    storage = SigningStorage()

    with pytest.raises(InvalidLakePath):
        TenantLake(storage, TENANT).presign_download(ID, name, expires=timedelta(seconds=60))
    assert storage.signed == []


def test_an_upload_url_names_one_file_in_the_tenants_uploads() -> None:
    storage = SigningStorage()

    key, _ = TenantLake(storage, TENANT).presign_upload(
        ID, "sales.csv", content_type="text/csv", size=10, expires=timedelta(minutes=5)
    )

    assert key == f"tenant={TENANT.tenant_id}/uploads/{ID}/sales.csv"
    assert storage.signed == [(key, 10, {CLASS_TAG: "uploads"})]


@pytest.mark.parametrize("name", ["../raw/x.parquet", "a/b.csv", ".."])
def test_an_upload_url_cannot_leave_its_prefix(name: str) -> None:
    storage = SigningStorage()

    with pytest.raises(InvalidLakePath):
        TenantLake(storage, TENANT).presign_upload(
            ID, name, content_type="text/csv", size=1, expires=timedelta(minutes=5)
        )
    assert storage.signed == []


def test_a_finished_table_is_known_before_any_rewrite() -> None:
    lake = TenantLake(MemoryStorage(), TENANT)
    prefix = lake.layout.raw("demand_history", date(2026, 1, 5), ID)
    table = arrow_schema(CONTRACTS["demand_history"]).empty_table()

    assert asyncio.run(lake.has_table(prefix)) is False
    asyncio.run(lake.write_table(prefix, table))
    assert asyncio.run(lake.has_table(prefix)) is True


def test_the_manifest_records_each_part_checksum(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("horizon.core.lake.PART_ROWS", 2)
    storage = MemoryStorage()
    lake = TenantLake(storage, TENANT)
    prefix = lake.layout.features(ID, ID)
    keys = asyncio.run(lake.write_table(prefix, pa.table({"n": [1, 2, 3]})))

    manifest = asyncio.run(lake.verify_table(prefix))

    assert manifest.rows == 3
    assert [part.rows for part in manifest.parts] == [2, 1]
    assert [part.sha256 for part in manifest.parts] == [
        hashlib.sha256(storage.objects[key][0]).hexdigest() for key in keys
    ]


def test_verifying_refuses_a_changed_or_missing_part() -> None:
    storage = MemoryStorage()
    lake = TenantLake(storage, TENANT)
    prefix, other = lake.layout.features(ID, ID), lake.layout.features(ID, uuid.uuid4())
    asyncio.run(lake.write_table(prefix, pa.table({"n": [1, 2, 3]})))
    asyncio.run(lake.write_table(other, pa.table({"n": [4, 5, 6]})))  # same row count: only the checksum differs
    part = prefix.key + "part-00000.parquet"
    original = storage.objects[part]

    storage.objects[part] = storage.objects[other.key + "part-00000.parquet"]
    with pytest.raises(InvalidLakePath):
        asyncio.run(lake.verify_table(prefix))
    with pytest.raises(InvalidLakePath):
        asyncio.run(lake.read_table(prefix))
    del storage.objects[part]
    with pytest.raises(InvalidLakePath):
        asyncio.run(lake.verify_table(prefix))
    storage.objects[part] = original
    assert asyncio.run(lake.verify_table(prefix)).rows == 3
