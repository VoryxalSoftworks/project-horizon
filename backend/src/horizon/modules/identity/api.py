"""Public interface of the identity module.

This is the only file other modules may import (repository-structure §2, enforced by import-linter).
The permission matrix is in `horizon.core.permissions`, since every module's routes declare a permission.
"""

from horizon.modules.identity.application.keys import find_key
from horizon.modules.identity.http.router import router
from horizon.modules.identity.infrastructure.preferences_table import read_locale as chosen_locale

__all__: list[str] = ["chosen_locale", "find_key", "router"]
