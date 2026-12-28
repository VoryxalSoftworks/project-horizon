"""The TXT records of a name, as the resolvers of the process answer (issue #37)."""

from __future__ import annotations

import dns.asyncresolver
import dns.exception
import dns.resolver

from horizon.modules.tenancy.domain.errors import IdentityProviderUnavailable

_SECONDS = 10.0


async def txt_records(name: str) -> frozenset[str]:
    """Empty when the name has none. Raises `IdentityProviderUnavailable` when no resolver answers: a retry can."""
    try:
        answer = await dns.asyncresolver.resolve(f"{name}.", "TXT", lifetime=_SECONDS)
    except (dns.resolver.NXDOMAIN, dns.resolver.NoAnswer, dns.resolver.YXDOMAIN):
        return frozenset()
    except dns.resolver.NoNameservers:  # the domain's own servers fail, or refuse
        return frozenset()
    except dns.exception.DNSException:
        raise IdentityProviderUnavailable("no DNS resolver answered") from None
    return frozenset(b"".join(record.strings).decode("ascii", "replace") for record in answer)
