"""Which URLs an endpoint may have, and which addresses are the internet's."""

from __future__ import annotations

import pytest

from horizon.modules.webhooks.domain.errors import InvalidWebhookUrl
from horizon.modules.webhooks.domain.targets import checked_url, host_of, is_public, target_of


@pytest.mark.parametrize(
    "url",
    [
        "https://hooks.example.com/horizon",
        "https://hooks.example.com:443/a?code=x%20y",
        "https://xn--caf-dma.example.com",
        "https://a-b.example.co/",
    ],
)
def test_https_urls_with_a_name_are_taken_as_they_are(url: str) -> None:
    assert checked_url(url) == url


@pytest.mark.parametrize(
    "url",
    [
        "",
        "http://hooks.example.com/",
        "HTTPS://hooks.example.com/",
        "ftp://hooks.example.com/",
        "//hooks.example.com/",
        "https://hooks.example.com:8443/",
        "https://hooks.example.com:0/",
        "https://hooks.example.com:/",
        "https://hooks.example.com:x/",
        "https://user:pass@hooks.example.com/",
        "https://@hooks.example.com/",
        "https://hooks.example.com/#x",
        "https://localhost/",
        "https://127.0.0.1/",
        "https://2130706433/",
        "https://0x7f.0.0.1/",
        "https://127.1/",
        "https://[::1]/",
        "https://hooks.example.com./",
        "https://-a.example.com/",
        "https://exa mple.com/",
        "https://hooks.example.com/\r\nX-Injected: 1",
        "https://hooks.example.com\\@internal.example.com/",
        "https://café.example.com/",
        "https://ho_oks.example.com/",
        "https://hooks.example.com/" + "a" * 2048,
    ],
)
def test_other_urls_are_refused_without_repeating_them(url: str) -> None:
    with pytest.raises(InvalidWebhookUrl) as refused:
        checked_url(url)
    assert not url or url not in str(refused.value)


def test_the_host_of_a_url_leaves_out_what_may_be_a_token() -> None:
    assert host_of("https://hooks.example.com:443/T0KEN?code=T0KEN") == "hooks.example.com"


@pytest.mark.parametrize(
    ("url", "target"),
    [
        ("https://hooks.example.com", "/"),
        ("https://hooks.example.com:443/a/b;token=x?code=y%20z&c", "/a/b;token=x?code=y%20z&c"),
        ("https://hooks.example.com?a=1", "/?a=1"),
        ("https://hooks.example.com//hooks.example.com/a?", "//hooks.example.com/a?"),
    ],
)
def test_the_target_is_the_rest_of_the_url_as_it_was_typed(url: str, target: str) -> None:
    assert target_of(checked_url(url)) == target


@pytest.mark.parametrize("address", ["93.184.216.34", "8.8.8.8", "2606:2800:220:1:248:1893:25c8:1946"])
def test_addresses_of_the_internet(address: str) -> None:
    assert is_public(address)


@pytest.mark.parametrize(
    "address",
    [
        "0.0.0.0",  # noqa: S104 - refused
        "10.0.0.1",
        "100.64.0.1",
        "100.100.100.200",
        "127.0.0.1",
        "169.254.169.254",
        "172.16.0.1",
        "192.0.0.1",
        "192.0.2.1",
        "192.168.1.1",
        "198.18.0.1",
        "224.0.0.1",
        "240.0.0.1",
        "255.255.255.255",
        "::",
        "::1",
        "::7f00:1",
        "::ffff:127.0.0.1",
        "::ffff:8.8.8.8",
        "64:ff9b::a9fe:a9fe",
        "64:ff9b:1::1",
        "2001:0:4136:e378:8000:63bf:3fff:fdd2",
        "2001:db8::1",
        "2002:7f00:1::1",
        "fc00::1",
        "fd00:ec2::254",
        "fe80::1",
        "fe80::1%eth0",
        "fec0::1",
        "ff02::1",
        "ff0e::1",
        "not an address",
        "",
    ],
)
def test_addresses_that_are_not(address: str) -> None:
    assert not is_public(address)
