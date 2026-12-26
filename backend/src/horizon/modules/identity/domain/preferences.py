"""What a user chose for themselves in a tenant."""

from __future__ import annotations

from typing import Literal

# The web app's languages (apps/web/src/i18n/locales.ts), and the check of `identity.user_preferences`.
Locale = Literal["pt-BR", "en", "es-419"]
