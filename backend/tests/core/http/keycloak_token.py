"""An access token for a tenant's synthetic user on the local stack's Keycloak, for checks that call a deployed
API as a browser user would (the preview job of CI, #152):

    python tests/core/http/keycloak_token.py --tenant <id> --roles planning-admin --out <file>

Creates a member of the tenant's organization with the roles, and the organization when `create-tenant` made none, since
a tenant with two is refused by the identity worker. Then signs in through the web client (setting up OTP
when the realm asks for it) and writes only the access token to `--out`, never to the output.

With `--account-out` it writes the user's name, password and one-time-code secret instead, as the variables of the
browser test (apps/web/e2e, #87), which signs in itself."""

from __future__ import annotations

import argparse
import base64
import sys
import uuid
from collections.abc import Sequence
from pathlib import Path

from keycloak_support import Admin, User, browser_login


def account(user: User) -> str:
    """The user's sign-in as shell variables. The secret is in base32, as an authenticator app takes it."""
    secret = base64.b32encode((user.otp_secret or "").encode()).decode()
    values = {"USER": user.username, "PASSWORD": user.password, "OTP_SECRET": secret}
    return "".join(f"HORIZON_E2E_{name}='{value}'\n" for name, value in values.items())


def organization_of(admin: Admin, tenant_id: uuid.UUID) -> str:
    found = admin.get("/organizations", q=f"tenant_id:{tenant_id}")
    if isinstance(found, list) and found:
        return str(found[0]["id"])
    return admin.organization(tenant_id)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--tenant", type=uuid.UUID, required=True)
    parser.add_argument("--roles", nargs="+", default=["viewer"])
    wanted = parser.add_mutually_exclusive_group(required=True)
    wanted.add_argument("--out", type=Path, help="where to write an access token")
    wanted.add_argument("--account-out", type=Path, help="where to write the user's sign-in instead")
    arguments = parser.parse_args(argv)

    admin = Admin()  # never closed: closing deletes the user, and the stack is thrown away after the check
    admin.ensure_realm()
    organization = organization_of(admin, arguments.tenant)
    user = admin.user(organization, roles=tuple(arguments.roles), tenant_id=arguments.tenant)
    if arguments.account_out is not None:
        arguments.account_out.write_text(account(user), encoding="utf-8", newline="\n")
        print(f"sign-in of a {'/'.join(arguments.roles)} of tenant {arguments.tenant} written")
        return 0
    login = browser_login(user, set_up_otp=True)
    if login.tokens is None:
        print("keycloak: the sign-in did not finish", file=sys.stderr)
        return 1
    arguments.out.write_text(login.tokens["access_token"], encoding="utf-8")
    print(f"token for a {'/'.join(arguments.roles)} of tenant {arguments.tenant} written")
    return 0


if __name__ == "__main__":
    sys.exit(main())
