"""The two ClickHouse users of a tenant that the provisioner created (issue #608, ADR-0031). The provisioner asks for
them and cannot reach ClickHouse; a worker that holds the key of the passwords makes them."""

from __future__ import annotations

from datetime import timedelta

USERS_KIND = "clickhouse-users"  # its rows in core.due_work, and the workflow's type
USERS_ITEM = "users"

LOOK_EVERY = timedelta(seconds=1)
# How long an attempt at a request waits for them: two looks of the scheduler, which come every 30 s, and the work. The
# rest of the attempt's time (`ATTEMPT_TIMEOUT`) is for what comes before.
WAIT_AT_MOST = timedelta(seconds=75)
