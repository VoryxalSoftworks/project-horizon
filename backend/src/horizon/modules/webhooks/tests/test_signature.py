"""The signature, checked by a receiver written from the documentation (09-api-design §5) and not by the module."""

from __future__ import annotations

import hashlib
import hmac
import json
import uuid
from datetime import UTC, datetime

from horizon.modules.webhooks.domain.signature import new_secret, signature
from horizon.modules.webhooks.domain.webhooks import EventType, body_of

NOW = 1_798_200_000
BODY = body_of(
    uuid.UUID("0197f2f4-0000-7000-8000-000000000133"),
    EventType.RUN_COMPLETED,
    datetime(2026, 12, 25, 12, tzinfo=UTC),
    {"scope": "default", "run_id": "0197f2f4-0000-7000-8000-000000000001"},
)


def accepts(secret: str, header: str, body: bytes, now: int = NOW) -> bool:
    """What the documentation tells a receiver to do."""
    parts = [part.split("=", 1) for part in header.split(",")]
    sent_at = next(value for name, value in parts if name == "t")
    if abs(now - int(sent_at)) > 300:
        return False
    expected = hmac.new(secret.encode(), f"{sent_at}.".encode() + body, hashlib.sha256).hexdigest()
    return any(name == "v1" and hmac.compare_digest(expected, value) for name, value in parts)


def test_a_receiver_accepts_a_delivery_and_refuses_a_changed_or_an_old_one() -> None:
    secret = new_secret()
    header = signature([secret], NOW, BODY)

    assert accepts(secret, header, BODY)
    assert not accepts(secret, header, BODY.replace(b"completed", b"failed"))
    assert not accepts(new_secret(), header, BODY)
    assert not accepts(secret, header, BODY, now=NOW + 301)  # replayed later
    assert not accepts(secret, header.replace(f"t={NOW}", f"t={NOW + 301}"), BODY, now=NOW + 301)  # with a new time


def test_both_secrets_work_during_a_rotation() -> None:
    old, new = new_secret(), new_secret()
    header = signature([new, old], NOW, BODY)

    assert accepts(old, header, BODY) and accepts(new, header, BODY)
    assert not accepts(new_secret(), header, BODY)


def test_a_known_signature() -> None:
    """Fixed, so that a change that would break every receiver fails here."""
    assert signature(["whsec_test"], 1, b"{}") == (
        "t=1,v1=7500d5d4be4b3ef07af1fe56f7d522d135cdaa7530de557e67cc1049c52de094"
    )


def test_secrets_are_long_and_never_repeat() -> None:
    made = {new_secret() for _ in range(100)}
    assert len(made) == 100
    assert all(one.startswith("whsec_") and len(one) >= 49 for one in made)


def test_the_body_has_ids_only_in_a_fixed_order() -> None:
    assert json.loads(BODY) == {
        "id": "0197f2f4-0000-7000-8000-000000000133",
        "type": "forecast_run.completed",
        "created_at": "2026-12-25T12:00:00Z",
        "data": {"run_id": "0197f2f4-0000-7000-8000-000000000001", "scope": "default"},
    }
    assert BODY.index(b'"run_id"') < BODY.index(b'"scope"')  # whatever order the database gives them in
