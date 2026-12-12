"""Public interface of the catalog module: master data in the canonical shape (01-domain-model §2.1, §5).

This is the only file other modules may import (repository-structure §2, enforced by import-linter).
Every public function takes a `TenantContext`.
"""

from horizon.modules.catalog.application.master_data import (
    MasterDataLoad,
    load_master_data,
    read_known_codes,
    read_master_data,
)
from horizon.modules.catalog.domain.errors import (
    CatalogError,
    InvalidAttributes,
    InvalidDataset,
    InvalidHierarchy,
    MasterDataRejected,
)

__all__: list[str] = [
    "CatalogError",
    "InvalidAttributes",
    "InvalidDataset",
    "InvalidHierarchy",
    "MasterDataLoad",
    "MasterDataRejected",
    "load_master_data",
    "read_known_codes",
    "read_master_data",
]
