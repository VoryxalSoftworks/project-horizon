"""Forced row-level security on tenant tables (08-multi-tenancy-and-security §4.2)."""

from __future__ import annotations

import pytest

from horizon.core.tenant_tables import TENANT_SETTING, tenant_isolation_statements


def test_rls_is_enabled_forced_and_scoped_to_the_tenant_setting() -> None:
    statements = tenant_isolation_statements("forecast_runs", schema="planning")

    assert statements[0] == 'ALTER TABLE "planning"."forecast_runs" ENABLE ROW LEVEL SECURITY'
    assert statements[1] == 'ALTER TABLE "planning"."forecast_runs" FORCE ROW LEVEL SECURITY'
    policy = statements[2]
    assert policy.startswith('CREATE POLICY tenant_isolation ON "planning"."forecast_runs"')
    # No setting, or the empty value left after a `SET LOCAL` ends, matches no row instead of failing a cast.
    condition = f"tenant_id = NULLIF(current_setting('{TENANT_SETTING}', true), '')::uuid"
    assert f"USING ({condition})" in policy and f"WITH CHECK ({condition})" in policy


@pytest.mark.parametrize("name", ["", "Upper", "a-b", 'x"; DROP TABLE y; --', "1abc"])
def test_identifiers_are_restricted(name: str) -> None:
    with pytest.raises(ValueError):
        tenant_isolation_statements(name)
