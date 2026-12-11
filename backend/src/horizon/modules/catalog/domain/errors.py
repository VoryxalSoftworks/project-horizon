"""Typed errors of the catalog module. Raise them instead of returning error codes."""

from horizon.core.errors import HorizonError


class CatalogError(HorizonError):
    """Base of every catalog error; subclasses set a stable `code`."""

    code = "catalog_error"


class InvalidDataset(CatalogError):
    """A dataset does not pass its canonical contract; `report` says which rules, how often and where."""

    code = "invalid_dataset"

    def __init__(self, message: str, report: object) -> None:
        super().__init__(message)
        self.report = report


class InvalidHierarchy(CatalogError):
    """Levels, nodes and leaves do not form one tree per hierarchy (01-domain-model §5)."""

    code = "invalid_hierarchy"


class InvalidAttributes(CatalogError):
    """An `attributes` value is not a JSON object."""

    code = "invalid_attributes"
