"""What the sample is: its datasets, the order they load in, and the ids that make a repeated load the same one."""

from __future__ import annotations

import uuid
from uuid import UUID

# Each phase loads once the one before is committed: facts and hierarchies name codes of the master data, and the
# three hierarchy datasets commit together.
PHASES = (
    ("items", "locations", "customers", "channels"),
    ("hierarchy_levels", "hierarchy_nodes", "hierarchy_leaves"),
    ("demand_history", "inventory_snapshot"),
)
DATASETS = tuple(dataset for phase in PHASES for dataset in phase)

_IDS = UUID("5f0c1f0e-3a52-4b8e-9d0e-6a7c0d9b4e21")
_LOW = (1 << 80) - 1


def sample_id(tenant_id: UUID, name: str) -> UUID:
    """The id of one thing of the tenant's sample, the same at every attempt. Its first 48 bits, the time in a uuid7,
    are the tenant's own: uploads are listed newest first by id, and the sample is as old as the tenant."""
    named = uuid.uuid5(_IDS, f"{tenant_id}:{name}").int & _LOW
    version = named & ~(0xF << 76) | 0x7 << 76
    return UUID(int=tenant_id.int >> 80 << 80 | version)


def upload_ids(tenant_id: UUID) -> dict[str, UUID]:
    return {dataset: sample_id(tenant_id, dataset) for dataset in DATASETS}


def run_id(tenant_id: UUID) -> UUID:
    return sample_id(tenant_id, "forecast-run")


def file_name(dataset: str) -> str:
    """The file's name in the worker's image, and the one the tenant sees."""
    return f"{dataset}.parquet"
