"""Public interface of the identity module: the roles of a tenant's members (08 §3).

This is the only file other modules may import (repository-structure §2, enforced by import-linter). The
permission matrix itself is `horizon.core.permissions`, which every module's routes use.
"""

from horizon.modules.identity.application.members import RoleDirectory, change_roles
from horizon.modules.identity.domain.errors import IdentityError, MemberNotFound, RolesShared
from horizon.modules.identity.http.router import router
from horizon.modules.identity.infrastructure.keycloak_directory import KeycloakDirectory

__all__: list[str] = [
    "IdentityError",
    "KeycloakDirectory",
    "MemberNotFound",
    "RoleDirectory",
    "RolesShared",
    "change_roles",
    "router",
]
