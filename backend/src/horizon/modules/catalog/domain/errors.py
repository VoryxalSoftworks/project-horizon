"""Typed errors of the catalog module. Raise them instead of returning error codes."""

from horizon.core.errors import HorizonError


class CatalogError(HorizonError):
    """Base of every catalog error; subclasses set a stable `code`."""

    code = "catalog_error"
    status = 400
    title = "Catalog request rejected"


class InvalidDataset(CatalogError):
    """A dataset does not pass its canonical contract; `report` says which rules, how often and where."""

    code = "invalid_dataset"
    status = 422
    title = "Invalid dataset"

    def __init__(self, message: str, report: object) -> None:
        super().__init__(message)
        self.report = report


class InvalidHierarchy(CatalogError):
    """Levels, nodes and leaves do not form one tree per hierarchy (01-domain-model §5)."""

    code = "invalid_hierarchy"
    status = 422
    title = "Invalid hierarchy"


class InvalidAttributes(CatalogError):
    """An `attributes` value is not a JSON object."""

    code = "invalid_attributes"
    status = 422
    title = "Invalid attributes"


class MasterDataRejected(CatalogError):
    """The database refused a write. Only the SQLSTATE is kept: the driver's message can quote the row."""

    code = "master_data_rejected"
    status = 409
    title = "Master data rejected"

    def __init__(self, sqlstate: str | None) -> None:
        super().__init__(f"the database refused the master data (SQLSTATE {sqlstate or 'unknown'})")
        self.sqlstate = sqlstate


class EntityNotFound(CatalogError):
    """No item, location, customer or channel of the tenant has this id, or it did not exist yet at that time."""

    code = "entity_not_found"
    status = 404
    title = "Master data entity not found"


class EntityExists(CatalogError):
    """The code is taken: active, inactive or a placeholder. Change that entity instead of creating another."""

    code = "entity_exists"
    status = 409
    title = "Code already in master data"


class HierarchyVersionNotFound(CatalogError):
    code = "hierarchy_version_not_found"
    status = 404
    title = "Hierarchy version not found"


class HierarchyVersionConflict(CatalogError):
    """The tree was made from a version that is no longer the latest one."""

    code = "hierarchy_version_conflict"
    status = 409
    title = "Hierarchy changed meanwhile"
