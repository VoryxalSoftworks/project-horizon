"""Public interface of the catalog module: master data in the canonical shape (01-domain-model §2.1, §5).

This is the only file other modules may import (repository-structure §2, enforced by import-linter).
Every public function takes a `TenantContext`.
"""

from horizon.modules.catalog.application.master_data import (
    HIERARCHY_DATASETS,
    MasterDataLoad,
    add_placeholders_in,
    find_missing_codes,
    has_master_data,
    load_master_data,
    lock_hierarchies_in,
    lock_master_data_in,
    read_item_locations,
    read_items_launched_after,
    read_items_no_longer_sold,
    read_known_codes,
    read_location_places,
    read_master_data,
    replace_hierarchies_in,
    replace_item_locations_in,
    replace_master_data_in,
    unknown_location_codes_in,
)
from horizon.modules.catalog.domain.attributes import RefusedRows, refused_attributes
from horizon.modules.catalog.domain.errors import (
    CatalogError,
    InvalidAttributes,
    InvalidDataset,
    InvalidHierarchy,
    MasterDataRejected,
)
from horizon.modules.catalog.http.router import router
from horizon.modules.catalog.infrastructure.hierarchy_reads import read_latest as read_latest_hierarchy_versions_in
from horizon.modules.catalog.infrastructure.hierarchy_reads import read_level_counts as read_hierarchy_level_counts_in
from horizon.modules.catalog.infrastructure.hierarchy_reads import read_lines as read_hierarchy_lines_in
from horizon.modules.catalog.infrastructure.hierarchy_reads import read_member_names as read_member_names_in
from horizon.modules.catalog.infrastructure.hierarchy_reads import read_members as read_hierarchy_members_in
from horizon.modules.catalog.infrastructure.hierarchy_reads import read_node_names as read_node_names_in
from horizon.modules.catalog.infrastructure.hierarchy_scopes import all_inside as all_inside_scope_in
from horizon.modules.catalog.infrastructure.hierarchy_scopes import conditions_inside as inside_scope_in

__all__: list[str] = [
    "HIERARCHY_DATASETS",
    "CatalogError",
    "InvalidAttributes",
    "InvalidDataset",
    "InvalidHierarchy",
    "MasterDataLoad",
    "MasterDataRejected",
    "RefusedRows",
    "add_placeholders_in",
    "all_inside_scope_in",
    "find_missing_codes",
    "has_master_data",
    "inside_scope_in",
    "load_master_data",
    "lock_hierarchies_in",
    "lock_master_data_in",
    "read_hierarchy_level_counts_in",
    "read_hierarchy_lines_in",
    "read_hierarchy_members_in",
    "read_item_locations",
    "read_items_launched_after",
    "read_items_no_longer_sold",
    "read_known_codes",
    "read_latest_hierarchy_versions_in",
    "read_location_places",
    "read_master_data",
    "read_member_names_in",
    "read_node_names_in",
    "refused_attributes",
    "replace_hierarchies_in",
    "replace_item_locations_in",
    "replace_master_data_in",
    "router",
    "unknown_location_codes_in",
]
