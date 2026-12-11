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
