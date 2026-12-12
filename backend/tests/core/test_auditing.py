"""The marks that say what a route or an activity leaves in the audit log."""

from __future__ import annotations

import pytest

from horizon.core.auditing import audited, audited_actions, not_audited


def test_a_function_carries_the_actions_it_may_record() -> None:
    @audited("upload.inspected", "upload.rejected")
    def inspect() -> None: ...

    @not_audited("it changes nothing")
    def look() -> None: ...

    def forgotten() -> None: ...

    assert audited_actions(inspect) == ("upload.inspected", "upload.rejected")
    assert audited_actions(look) == ()
    assert audited_actions(forgotten) is None


@pytest.mark.parametrize("actions", [(), ("upload",), ("Upload.requested",), ("upload.requested", "x")])
def test_an_action_has_a_fixed_form(actions: tuple[str, ...]) -> None:
    with pytest.raises(ValueError, match="upload.requested"):
        audited(*actions)


def test_not_audited_needs_a_reason() -> None:
    with pytest.raises(ValueError, match="reason"):
        not_audited(" ")
