"""Where a notice leads."""

from __future__ import annotations

from uuid import UUID

import pytest

from horizon.modules.notifications.domain.notices import About

ONE, OTHER = UUID(int=1), UUID(int=2)


@pytest.mark.parametrize(
    ("about", "path"),
    [
        (About(run_id=ONE), f"/forecast-runs/{ONE}"),
        (About(calculation_id=ONE), "/purchases"),
        (About(plan_version_id=ONE, comment_id=OTHER), f"/plans/{ONE}?comment={OTHER}"),
        (About(plan_version_id=ONE), f"/plans/{ONE}"),  # the deadline of its demand review
        (About(plan_version_id=ONE, sop_cycle_id=OTHER, sop_stage="supply"), f"/plans/{ONE}"),
        (About(sop_cycle_id=OTHER, sop_stage="demand", sop_task_id=ONE), "/plans"),  # the cycle has no plan yet
        (About(), "/admin/sso"),
        (About(schedule=True), "/forecast-runs"),  # its forecast did not start: there is no run
        (About(support=True), "/admin/support-access"),
    ],
)
def test_a_notice_leads_to_what_it_is_of(about: About, path: str) -> None:
    assert about.path == path
