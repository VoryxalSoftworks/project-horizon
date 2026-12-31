"""Typed errors of the suppliers module. Raise them instead of returning error codes."""

from horizon.core.errors import HorizonError


class SuppliersError(HorizonError):
    """Base of every suppliers error; subclasses set a stable `code`."""

    code = "suppliers_error"
    status = 400
    title = "Suppliers request rejected"


class SupplierNotFound(SuppliersError):
    """The tenant has no supplier with this id, or it has ended and the request needs one in use."""

    code = "supplier_not_found"
    status = 404
    title = "Supplier not found"


class SupplierCodeTaken(SuppliersError):
    """Another supplier in use has this code."""

    code = "supplier_code_taken"
    status = 409
    title = "Supplier code already taken"


class SupplierLimitReached(SuppliersError):
    """The tenant has as many suppliers, people, shares or shared lines in use as it may."""

    code = "supplier_limit_reached"
    status = 409
    title = "Supplier limit reached"


class SupplierPersonNotFound(SuppliersError):
    """The supplier has no person with this id, or their access has ended and the request needs one that goes on."""

    code = "supplier_person_not_found"
    status = 404
    title = "Supplier's person not found"


class SupplierPersonExists(SuppliersError):
    """This address has an access or an invitation of the tenant already."""

    code = "supplier_person_exists"
    status = 409
    title = "Address already has access"


class SupplierAddressNotPossible(SuppliersError):
    """The address belongs to the company itself: a member's, or in a domain that it proved for its own sign-in."""

    code = "supplier_address_not_possible"
    status = 422
    title = "Address of the company"


class InvalidSupplierShare(SuppliersError):
    """What the share asks for cannot be shared: an item twice, or more lines than a copy has."""

    code = "invalid_supplier_share"
    status = 422
    title = "Invalid share"


class SupplierShareNotFound(SuppliersError):
    """The tenant has no share with this id, or it has ended and the request needs one in use."""

    code = "supplier_share_not_found"
    status = 404
    title = "Share not found"


class SupplierPlanNotFound(SuppliersError):
    """No plan of the share's scope is published."""

    code = "supplier_plan_not_found"
    status = 409
    title = "No published plan to share"


class SupplierCopyNotFound(SuppliersError):
    """No copy with this id."""

    code = "supplier_copy_not_found"
    status = 404
    title = "Copy not found"


class SupplierCopyWrongState(SuppliersError):
    """The copy is not in the state that the request needs."""

    code = "supplier_copy_wrong_state"
    status = 409
    title = "Copy in another state"


class SupplierCopyOutdated(SuppliersError):
    """The plan, its edits or the share changed since the copy was prepared."""

    code = "supplier_copy_outdated"
    status = 409
    title = "Copy out of date"


class SupplierAccessNotFound(SuppliersError):
    """The person has no access of this customer, or it has ended. Never says which."""

    code = "supplier_access_not_found"
    status = 404
    title = "No access"
