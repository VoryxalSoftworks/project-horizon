"""Which addresses a webhook may reach (08-multi-tenancy-and-security §9.2). `checked_url` refuses what is plainly wrong
when an endpoint is made. What protects the network is `is_public`: the sender asks it at every attempt, for the
addresses the name has then, and connects to no other."""

from __future__ import annotations

import re
from ipaddress import IPv6Address, ip_address, ip_network
from urllib.parse import urlsplit

from horizon.modules.webhooks.domain.errors import InvalidWebhookUrl

MAX_URL = 2048
PORT = 443
_LABEL = r"[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?"
# At least two labels, and a last one that starts with a letter: never an IP address, however it is written.
_HOST = re.compile(rf"(?=.{{1,253}}$)({_LABEL}\.)+[a-z]([a-z0-9-]{{0,61}}[a-z0-9])?", re.ASCII)
_VISIBLE = re.compile(r"[\x21-\x7e]+")
# IPv6 that carries an IPv4 address: what a gateway on the way makes of it is not ours to know.
_CARRIERS = tuple(ip_network(net) for net in ("::/96", "::ffff:0:0/96", "64:ff9b::/96", "2001::/32", "2002::/16"))


def checked_url(url: str) -> str:
    """`url`, when it is an HTTPS address on port 443 with a DNS name. Raises `InvalidWebhookUrl`, whose message
    never repeats the URL: it may carry a token."""
    if len(url) > MAX_URL or not _VISIBLE.fullmatch(url) or "\\" in url:
        raise InvalidWebhookUrl(f"a URL has at most {MAX_URL} visible ASCII characters, without backslashes")
    try:
        parts = urlsplit(url)
        host, port = parts.hostname, parts.port
    except ValueError:
        raise InvalidWebhookUrl("not a URL") from None
    if not url.startswith("https://"):  # as the table's check has it: `HTTPS://` too is refused here, not there
        raise InvalidWebhookUrl("only https:// URLs, in lower case")
    if "@" in parts.netloc:
        raise InvalidWebhookUrl("no user or password in the URL")
    if "#" in url:
        raise InvalidWebhookUrl("no fragment in the URL")
    if port not in (None, PORT) or parts.netloc.endswith(":"):
        raise InvalidWebhookUrl(f"only port {PORT}")
    if host is None or not _HOST.fullmatch(host):
        raise InvalidWebhookUrl("the host is a full DNS name, not an IP address")
    return url


def host_of(url: str) -> str:
    """The host of a checked URL."""
    return urlsplit(url).hostname or ""


def target_of(url: str) -> str:
    """What the request asks a checked URL's host for: the path and the query, as they were typed."""
    rest = url.removeprefix("https://").removeprefix(urlsplit(url).netloc)
    return rest if rest.startswith("/") else f"/{rest}"


def is_public(address: str) -> bool:
    """Whether `address` is an ordinary address of the internet: not private, loopback, link-local (cloud metadata),
    shared, reserved or multicast, nor IPv6 that carries an IPv4 address."""
    try:
        found = ip_address(address)
    except ValueError:
        return False
    if isinstance(found, IPv6Address) and (
        found.scope_id is not None or found.is_site_local or any(found in net for net in _CARRIERS)
    ):
        return False
    return found.is_global and not (found.is_multicast or found.is_reserved or found.is_unspecified)
