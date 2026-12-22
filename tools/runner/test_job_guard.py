"""The guard that refuses a job before its first step (issue #331)."""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "infra" / "runner"))

import job_guard  # noqa: E402


def event(author: str = "Ana", head: str | None = "o/r", sender: str | None = None) -> dict[str, Any]:
    repo = {"full_name": head} if head else None
    return {
        "repository": {"full_name": "o/r", "private": True},
        "sender": {"login": sender or author},
        "pull_request": {"user": {"login": author}, "head": {"repo": repo}},
    }


def test_takes_its_owners_pull_requests() -> None:
    assert job_guard.refusal("pull_request", event(), "ana") is None


def test_refuses_someone_elses_pull_request() -> None:
    assert "bob opened this one" in str(job_guard.refusal("pull_request", event("bob"), "ana"))


def test_refuses_someone_elses_push_to_its_owners_pull_request() -> None:
    assert "by bob" in str(job_guard.refusal("pull_request", event(sender="bob"), "ana"))


@pytest.mark.parametrize("head", ["ana/r", None])
def test_refuses_forks(head: str | None) -> None:
    assert "forks" in str(job_guard.refusal("pull_request", event(head=head), "ana"))


@pytest.mark.parametrize("name", ["push", "pull_request_target", "workflow_dispatch"])
def test_refuses_every_other_event(name: str) -> None:
    assert job_guard.refusal(name, event(), "ana")


def test_shared_runners_take_any_job_of_the_private_repository() -> None:
    assert job_guard.refusal("push", {"repository": {"private": True}}, "") is None


@pytest.mark.parametrize("author", ["ana", ""])
def test_no_runner_works_for_a_public_repository(author: str) -> None:
    """The last line of defence: the workflows do not ask for a PC then, and the service starts no runner."""
    public = {**event(), "repository": {"full_name": "o/r", "private": False}}
    assert "public" in str(job_guard.refusal("pull_request", public, author))


def test_a_refusal_ends_the_job(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    ended: list[bool] = []
    monkeypatch.setattr(job_guard, "end_job", lambda: ended.append(True))
    payload = tmp_path / "event.json"
    monkeypatch.setenv("GITHUB_EVENT_PATH", str(payload))
    monkeypatch.setenv("GITHUB_EVENT_NAME", "pull_request")
    monkeypatch.setenv("HORIZON_PR_AUTHOR", "ana")
    payload.write_text(json.dumps(event()), encoding="utf-8")
    assert job_guard.main() == 0 and not ended
    payload.write_text(json.dumps(event("bob")), encoding="utf-8")
    assert job_guard.main() == 1 and len(ended) == 1
    for unreadable in ("not json", '{"repository": {}}'):  # refuse
        ended.clear()
        payload.write_text(unreadable, encoding="utf-8")
        assert job_guard.main() == 1 and len(ended) == 1


def test_the_image_runs_the_guard() -> None:
    dockerfile = (ROOT / "infra/runner/Dockerfile").read_text(encoding="utf-8")
    assert "ENV ACTIONS_RUNNER_HOOK_JOB_STARTED=/opt/horizon/job-started.sh" in dockerfile
    assert "COPY --chmod=0755 job-started.sh job_guard.py /opt/horizon/" in dockerfile
