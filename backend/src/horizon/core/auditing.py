"""How a route or an activity says what it leaves in the audit log (08-multi-tenancy-and-security §10).

Every `/v1` route that is not a `GET`, and every workflow activity, is marked `@audited("upload.requested")`
with the actions it may record, or `@not_audited("reason")`. Tests fail for one that has neither mark
(`horizon.core.http.conventions`, tests/entrypoints/test_worker.py). The mark records nothing itself: the
service does, with `horizon.modules.audit.api.record`, in the transaction of the change.
"""

from __future__ import annotations

import re
from collections.abc import Callable

# `<what>.<past participle>`, both in snake case. Stable: the log keeps them for years.
ACTION = re.compile(r"[a-z]+(?:_[a-z]+)*\.[a-z]+(?:_[a-z]+)*")


def audited[F: Callable[..., object]](*actions: str) -> Callable[[F], F]:
    """Mark a route or an activity with the actions it may record."""
    if not actions or any(not ACTION.fullmatch(action) for action in actions):
        raise ValueError("audited names actions like 'upload.requested'")
    return _mark(actions)


def not_audited[F: Callable[..., object]](reason: str) -> Callable[[F], F]:
    """Mark a route or an activity that changes nothing worth recording, and say why."""
    if not reason.strip():
        raise ValueError("not_audited needs a reason")
    return _mark(())


def audited_actions(function: object) -> tuple[str, ...] | None:
    """The actions a function is marked with, () for `not_audited`, None without a mark."""
    marked: tuple[str, ...] | None = getattr(function, "__audited_actions__", None)
    return marked


def _mark[F: Callable[..., object]](actions: tuple[str, ...]) -> Callable[[F], F]:
    def mark(function: F) -> F:
        function.__audited_actions__ = actions  # type: ignore[attr-defined]
        return function

    return mark
