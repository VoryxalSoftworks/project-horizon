"""Public interface of the identity module.

This is the only file other modules may import (repository-structure §2, enforced by import-linter).
The scheduler tells of the end of a directory's key with `remind_of_scim_keys`, for each `REMINDER_KIND` row: a
`SCIM_KEY_ENDING_TOPIC` event of the outbox (issue #592).
The permission matrix is in `horizon.core.permissions`, since every module's routes declare a permission.
"""

from horizon.modules.identity.application.key_reminders import remind_of_scim_keys
from horizon.modules.identity.application.keys import find_key, record_use
from horizon.modules.identity.domain.key_reminders import REMINDER_KIND, SCIM_KEY_ENDING_TOPIC
from horizon.modules.identity.http.provisioning import router as provisioning_router
from horizon.modules.identity.http.router import router
from horizon.modules.identity.infrastructure.preferences_table import read_locale as chosen_locale

__all__: list[str] = [
    "REMINDER_KIND",
    "SCIM_KEY_ENDING_TOPIC",
    "chosen_locale",
    "find_key",
    "provisioning_router",
    "record_use",
    "remind_of_scim_keys",
    "router",
]
