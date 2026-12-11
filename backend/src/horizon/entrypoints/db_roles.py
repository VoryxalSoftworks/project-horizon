"""`python -m horizon.entrypoints.db_roles`: create or update the database roles on the local stack.

`make up` runs it after the containers are healthy, and the CI jobs that need a database run it first. It
connects as the local administrator and is idempotent. Deployed environments declare the roles in their own
infrastructure instead (`horizon.core.db_roles`), so it refuses to run there.
"""

from __future__ import annotations

import argparse
import asyncio
import sys
from collections.abc import Sequence

from horizon.core.db_roles import ADMIN, bootstrap_database, ensure_local, local_passwords
from horizon.core.settings import SettingsError, load_settings


def main(argv: Sequence[str] | None = None) -> int:
    argparse.ArgumentParser(prog="horizon.entrypoints.db_roles", description=__doc__).parse_args(argv)
    try:
        settings = load_settings(local_database_role=ADMIN)
    except SettingsError as exc:
        print(exc, file=sys.stderr)
        return 2
    try:
        ensure_local(settings)
    except ValueError as exc:
        print(exc, file=sys.stderr)
        return 2
    asyncio.run(bootstrap_database(settings, local_passwords()))
    print(f"database roles ready on {settings.pg_database!r}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
