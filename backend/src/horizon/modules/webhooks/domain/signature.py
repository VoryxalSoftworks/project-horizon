"""How a delivery is signed (09-api-design §5): `Horizon-Signature: t=<unix time>,v1=<hex>`, where `v1` is the
HMAC-SHA256 of `<t>.<body>` under the endpoint's secret. During a rotation there is a `v1` for each secret. Every
attempt has its own time, so a receiver refuses an old one. The event's id is the same in every attempt and tells a
repeat."""

from __future__ import annotations

import hashlib
import hmac
import secrets
from collections.abc import Sequence

HEADER = "Horizon-Signature"
PREFIX = "whsec_"


def new_secret() -> str:
    """256 random bits. The whole text, prefix included, is the key."""
    return PREFIX + secrets.token_urlsafe(32)


def signature(keys: Sequence[str], timestamp: int, body: bytes) -> str:
    """The header's value, with a `v1` under each of `keys`."""
    signed = f"{timestamp}.".encode() + body
    macs = (hmac.new(key.encode(), signed, hashlib.sha256).hexdigest() for key in keys)
    return ",".join([f"t={timestamp}", *(f"v1={mac}" for mac in macs)])
