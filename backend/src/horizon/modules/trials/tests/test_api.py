"""The parts of the sample load that need no network."""

from uuid import UUID

from horizon.core.canonical.contracts import CONTRACTS
from horizon.core.ids import made_at, uuid7
from horizon.modules.trials.domain import sample


def test_the_sample_is_every_dataset_of_the_generator() -> None:
    assert len(sample.DATASETS) == len(set(sample.DATASETS)) == 9
    assert set(sample.DATASETS) <= set(CONTRACTS)


def test_ids_are_the_tenants_own_and_the_same_every_time() -> None:
    one, other = uuid7(), UUID("0193b0a0-0000-7000-8000-000000000001")
    mine = {*sample.upload_ids(one).values(), sample.run_id(one)}
    assert mine == {*sample.upload_ids(one).values(), sample.run_id(one)}
    assert len(mine) == 10
    assert mine.isdisjoint({*sample.upload_ids(other).values(), sample.run_id(other)})
    assert {(made_at(found), found.version) for found in mine} == {(made_at(one), 7)}
