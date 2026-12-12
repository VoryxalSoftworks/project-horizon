from ipaddress import ip_address

import pytest

from horizon.modules.audit.api import Actor, ActorType
from horizon.modules.audit.domain.event import MAX_USER_AGENT


def test_a_user_acts_from_an_address_and_a_browser() -> None:
    actor = Actor.user("subject-1", host="2001:db8::1", user_agent="Mozilla/5.0")

    assert (actor.type, actor.id) == (ActorType.USER, "subject-1")
    assert (actor.ip, actor.user_agent) == (ip_address("2001:db8::1"), "Mozilla/5.0")


def test_an_ipv4_address_is_stored_as_one_also_from_a_dual_stack_socket() -> None:
    assert Actor.user("subject-1", host="::ffff:10.1.2.3").ip == ip_address("10.1.2.3")


@pytest.mark.parametrize("host", [None, "testclient", "", "10.0.0.1, 10.0.0.2"])
def test_a_peer_without_a_valid_address_has_none(host: str | None) -> None:
    assert Actor.user("subject-1", host=host).ip is None


def test_the_user_agent_is_bounded_and_printable() -> None:
    assert Actor.user("s", user_agent="a\x00b\r\nc" + "x" * 1000).user_agent == ("abc" + "x" * 1000)[:MAX_USER_AGENT]
    assert Actor.user("s", user_agent="\x00").user_agent is None


def test_an_actor_has_an_id() -> None:
    with pytest.raises(ValueError, match="id"):
        Actor.system("")
