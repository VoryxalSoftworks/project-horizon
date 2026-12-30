"""The gateway never holds the key that signs job plans (issue #507)."""

from __future__ import annotations

import pytest

from horizon.core.settings import SettingsError, load_settings
from horizon_gateway.app import create_app


def test_a_deployed_gateway_refuses_to_start_with_the_plan_key() -> None:
    settings = load_settings()
    create_app(settings, readiness_checks={})  # local: every process has the same defaults

    others = (
        *("ch_provisioner_password", "keycloak_members_secret", "keycloak_provisioner_secret", "smtp_password"),
        "keycloak_supplier_accounts_secret",
    )
    deployed = {
        "environment": "production",
        **dict.fromkeys(others),
        "tenant_key_policy": None,
    }  # with no other secret that is not its own
    with pytest.raises(SettingsError, match="HORIZON_PLAN_KEY"):
        create_app(settings.model_copy(update=deployed), readiness_checks={})
