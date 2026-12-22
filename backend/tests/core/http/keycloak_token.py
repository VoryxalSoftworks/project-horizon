"""An access token for a tenant's synthetic user on the local stack's Keycloak, for checks that call a deployed
API as a browser user would (the preview job of CI, #152):

    python tests/core/http/keycloak_token.py --tenant <id> --roles planning-admin --out <file>

Creates the tenant's organization and a member with the roles, signs in through the web client (setting up OTP
when the realm asks for it) and writes only the access token to `--out`, never to the output."""

from __future__ import annotations

import argparse
import sys
import uuid
from collections.abc import Sequence
from pathlib import Path

from keycloak_support import Admin, browser_login


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--tenant", type=uuid.UUID, required=True)
    parser.add_argument("--roles", nargs="+", default=["viewer"])
    parser.add_argument("--out", type=Path, required=True)
    arguments = parser.parse_args(argv)

    admin = Admin()  # never closed: closing deletes the user, and the stack is thrown away after the check
    admin.ensure_realm()
    user = admin.user(admin.organization(arguments.tenant), roles=tuple(arguments.roles), tenant_id=arguments.tenant)
    login = browser_login(user, set_up_otp=True)
    if login.tokens is None:
        print("keycloak: the sign-in did not finish", file=sys.stderr)
        return 1
    arguments.out.write_text(login.tokens["access_token"], encoding="utf-8")
    print(f"token for a {'/'.join(arguments.roles)} of tenant {arguments.tenant} written")
    return 0


if __name__ == "__main__":
    sys.exit(main())
