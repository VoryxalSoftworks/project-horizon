"""What people see live: the state of what they have open, and who else has it open (issue #109, 09-api-design §5).

A module supplies a `LiveTopic`, such as the plan versions of planning. The socket (`horizon.core.http.live`) lets a
`Viewer` join the topic of one row, and the process's one `LiveHub` keeps its viewers up to date:

- **State, never changes.** What is sent is how the row is now. One that is lost, late or repeated does no harm, and
  whoever comes back gets the state again. A state older than the one shown is dropped (`TopicState.order`).
- **PostgreSQL is the truth, Valkey a hint.** A process that changed something publishes "look at this row" on the
  tenant's channel. Each process with viewers then reads the row, under the tenant's row-level security, once for all
  of them. A wrong hint can only cause a read inside the tenant.
- **Without a hint** changes still arrive: every row that is open is read again each `SWEEP` seconds, one query per
  tenant. A row on which work goes on (`TopicState.moving`) is read each second, because workers hold no credentials
  of the cache and so cannot say that they are done.
- **Presence** is a hash in Valkey per row, with an entry per connection that ends `PRESENT_FOR` seconds after its last
  sign. It holds user ids and the codes of a cell, never an address: those are read from the tenant's members. Without
  Valkey nobody is shown.
- **Bounds.** A viewer has no queue: of each kind of message only the newest waits, so a slow client costs one message.
  A tenant has one read at a time and the process `READERS`, each of `READ_WITHIN` at most, so requests keep the rest
  of the pool.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import math
import time
import uuid
from collections.abc import AsyncIterator, Collection, Coroutine, Iterable, Mapping
from dataclasses import dataclass, field
from typing import Any, Protocol
from uuid import UUID

from redis.asyncio import Redis

from horizon.core.permissions import Permission
from horizon.core.tenancy import TenantContext
from horizon.core.unit_of_work import UnitOfWork
from horizon.core.valkey import CommandBatcher, Script, ValkeyUnavailable

TICK = 0.2  # seconds between looks at what is due
SOON = 0.5  # seconds between two reads of one row, however many hints come
SWEEP = 15.0  # seconds after which every open row is read again, hint or not
OFTEN, OFTEN_FOR, SELDOM = 1.0, 30.0, 5.0  # while work goes on: how often a row is read, for how long, and then
READERS = 4  # tenants read at the same time: a third of the process's pool, so requests keep the rest
READ_WITHIN = 5.0  # seconds a read may take
ROWS_AT_ONCE = 500  # rows in one query
PRESENT_FOR = 45.0  # seconds an entry lasts after its last sign
BEAT = 15.0  # seconds between two signs of a connection
PEOPLE = 50  # listed by name at most; the count has them all
ENTRIES = 2_000  # connections that the presence of one row holds
KNOWN_FOR = 300.0  # seconds an address is remembered
MAX_PLACE = 2048  # bytes of the cell that somebody is on
TIMEOUT, WAIT_LIMIT = 0.1, 0.75  # seconds Valkey has, as for the rate limits
WARN_EVERY = 60.0

logger = logging.getLogger("horizon.live")

# KEYS[1] the row's hash. ARGV: the connection, its entry, how long it lasts in ms, the most entries.
# An entry is `<when it ends, in ms>|<JSON>`, by the server's clock.
_PUT = Script("""
if redis.call('HEXISTS', KEYS[1], ARGV[1]) == 0 and redis.call('HLEN', KEYS[1]) >= tonumber(ARGV[4]) then
  return 0
end
local t = redis.call('TIME')
local ends = tonumber(t[1]) * 1000 + math.floor(tonumber(t[2]) / 1000) + tonumber(ARGV[3])
redis.call('HSET', KEYS[1], ARGV[1], string.format('%d', ends) .. '|' .. ARGV[2])
redis.call('PEXPIRE', KEYS[1], ARGV[3])
return 1
""")
# KEYS[1] as above. Returns the entries that have not ended, and drops the others.
_READ = Script("""
local t = redis.call('TIME')
local now = tonumber(t[1]) * 1000 + math.floor(tonumber(t[2]) / 1000)
local found = {}
local all = redis.call('HGETALL', KEYS[1])
for i = 1, #all, 2 do
  local bar = string.find(all[i + 1], '|', 1, true)
  if tonumber(string.sub(all[i + 1], 1, bar - 1)) > now then
    table.insert(found, string.sub(all[i + 1], bar + 1))
  else
    redis.call('HDEL', KEYS[1], all[i])
  end
end
return found
""")


@dataclass(frozen=True, slots=True)
class TopicState:
    """How a row is now. `payload` goes to the clients. No number of `order` ever goes down for a row, so of two
    states read at once the older one is known. `moving`: background work on it has not ended."""

    order: tuple[int, ...]
    payload: Mapping[str, Any]
    moving: bool = False


class LiveTopic(Protocol):
    """What a module lets people follow. Every method acts inside the tenant of `context`."""

    @property
    def kind(self) -> str: ...  # the topic is `<kind>:<id>`

    @property
    def permission(self) -> Permission: ...

    def place(self, sent: object) -> dict[str, Any]:
        """The cell that a client says it is on, checked. Raises ValueError."""
        ...

    async def read(self, work: UnitOfWork, context: TenantContext, ids: Collection[UUID]) -> Mapping[UUID, TopicState]:
        """The rows that the tenant has; the others are left out."""
        ...

    async def emails(self, work: UnitOfWork, context: TenantContext, users: Collection[str]) -> Mapping[str, str]:
        """The addresses of those who are members of the tenant."""
        ...


type RoomKey = tuple[UUID, str, UUID]  # tenant, kind, row


@dataclass(eq=False)
class Viewer:
    """One connection. `outbox` holds the newest message of each kind and topic, and `wake` says that there is one."""

    context: TenantContext
    user_id: str
    id: str = field(default_factory=lambda: uuid.uuid4().hex)
    outbox: dict[tuple[str, str], dict[str, Any]] = field(default_factory=dict)
    wake: asyncio.Event = field(default_factory=asyncio.Event)

    def tell(self, message: dict[str, Any]) -> None:
        self.outbox[str(message["type"]), str(message.get("topic", ""))] = message
        self.wake.set()


@dataclass(eq=False)
class _Entry:
    """A viewer in a room, and what the others see of them."""

    place: dict[str, Any] | None = None
    editing: bool = False
    next_beat: float = 0.0
    shown: str = ""  # the newest people sent, or kept for `join`, so that the same ones are not sent again
    let_in: bool = False  # their own read found the row. Until then the others see them, and they are told nothing
    missed: bool = False  # the hub found no row meanwhile, and did not say so


@dataclass(eq=False)
class _Room:
    context: TenantContext
    topic: LiveTopic
    id: UUID
    viewers: dict[Viewer, _Entry] = field(default_factory=dict)
    state: TopicState | None = None
    dirty: bool = False
    next_read: float = 0.0  # while it is moving
    not_before: float = 0.0  # for a hint
    moving_since: float | None = None
    people_dirty: bool = True
    next_people: float = 0.0
    connections: int = 0  # in every process, as far as Valkey says

    @property
    def name(self) -> str:
        return f"{self.topic.kind}:{self.id}"

    @property
    def crowd(self) -> int:
        return max(self.connections, len(self.viewers))


@dataclass(eq=False)
class _Tenant:
    context: TenantContext
    rooms: dict[RoomKey, _Room] = field(default_factory=dict)
    next_sweep: float = 0.0
    at_work: asyncio.Task[None] | None = None
    people_at_work: asyncio.Task[None] | None = None
    emails: dict[str, tuple[str | None, float]] = field(default_factory=dict)  # and until when it is known


def pace(connections: int) -> int:
    """Seconds over which a client spreads its next read of the numbers, and the least between two of them. An edit of
    somebody else costs a page with one row open 12 tokens (measured: the list twice, two pages of the grid) of the
    tenant's 6,000 a minute: with this, everybody who has one plan open spends at most half of them. A client with more
    rows open waits longer by itself."""
    return max(2, math.ceil(connections * 12 / 50))


class LiveHub:
    """The process's open rows and their viewers. `client` None: this process alone, and nobody's presence."""

    def __init__(self, work: UnitOfWork | None, client: Redis | None, topics: Iterable[LiveTopic]) -> None:
        self.topics: Mapping[str, LiveTopic] = {topic.kind: topic for topic in topics}
        self._work = work
        self._client = client
        self._commands = (
            CommandBatcher(client, scripts=(_PUT, _READ), timeout=TIMEOUT, max_wait=WAIT_LIMIT) if client else None
        )
        self._tenants: dict[UUID, _Tenant] = {}
        self._readers = asyncio.Semaphore(READERS)
        self._sent: set[asyncio.Task[None]] = set()  # hints and goodbyes on their way
        self._warned_at = -math.inf

    @contextlib.asynccontextmanager
    async def running(self) -> AsyncIterator[LiveHub]:
        """The hub's loops, for as long as the process serves."""
        if self._commands is not None:
            await self._commands.warm_up()
        loops = [asyncio.create_task(self._keep_up())]
        if self._client is not None:
            loops.append(asyncio.create_task(self._listen(self._client)))
        try:
            yield self
        finally:
            tenants = self._tenants.values()
            work = [task for one in tenants for task in (one.at_work, one.people_at_work) if task is not None]
            for task in (*loops, *work):
                task.cancel()
            await asyncio.gather(*loops, *work, *self._sent, return_exceptions=True)

    # ---- viewers ---------------------------------------------------------------------------------------------- #

    async def join(self, viewer: Viewer, topic: LiveTopic, row: UUID) -> bool:
        """Follow a row: its state now is sent at once. False, and nothing followed, when the tenant has no such row."""
        key = (viewer.context.tenant_id, topic.kind, row)
        sweep = time.monotonic() + SWEEP
        tenant = self._tenants.setdefault(viewer.context.tenant_id, _Tenant(viewer.context, next_sweep=sweep))
        room = tenant.rooms.setdefault(key, _Room(viewer.context, topic, row))
        entry = room.viewers.setdefault(viewer, _Entry())  # before the read, so that no change falls in between
        try:
            async with asyncio.timeout(READ_WITHIN):
                found = await topic.read(self._unit_of_work, viewer.context, [row])
        except BaseException:
            self.leave(viewer, topic.kind, row)  # with a goodbye: the others may have been told of them
            raise
        if viewer not in room.viewers:  # it left while this was read
            return True
        if row not in found:
            self.leave(viewer, topic.kind, row)
            return False
        self._show(room, found[row])
        self._tell_state(viewer, room)
        if not entry.let_in:
            entry.let_in = True
            if entry.shown:  # who was there while this was read
                viewer.tell(json.loads(entry.shown))
            if entry.missed:  # deleted since this read, or made before it: the hub's next read says which
                room.dirty = True
        room.people_dirty = True
        return True

    def leave(self, viewer: Viewer, kind: str, row: UUID) -> None:
        key = (viewer.context.tenant_id, kind, row)
        if self._forget(viewer, key) and self._commands is not None:
            self._send(self._say_goodbye(self._commands, viewer, key))
        for waiting in [one for one in viewer.outbox if one[1] == f"{kind}:{row}"]:
            del viewer.outbox[waiting]

    def leave_all(self, viewer: Viewer) -> None:
        tenant = self._tenants.get(viewer.context.tenant_id)
        for _, kind, row in [key for key, room in tenant.rooms.items() if viewer in room.viewers] if tenant else ():
            self.leave(viewer, kind, row)

    def move(self, viewer: Viewer, kind: str, row: UUID, place: dict[str, Any] | None, *, editing: bool) -> None:
        """What the viewer is on. Told to the others with the next look at the room."""
        room = self._room((viewer.context.tenant_id, kind, row))
        entry = room.viewers.get(viewer) if room else None
        if entry is None or (entry.place, entry.editing) == (place, editing):
            return
        entry.place, entry.editing, entry.next_beat = place, editing, 0.0

    def changed(self, context: TenantContext, kind: str, row: UUID) -> None:
        """Say that a row changed, after the change was committed. Never waits and never fails: without the hint the
        row is read at the next sweep."""
        self._mark(context.tenant_id, "s", kind, row)
        if self._commands is not None:
            self._send(self._publish(self._commands, context.tenant_id, f"s:{kind}:{row}"))

    def _forget(self, viewer: Viewer, key: RoomKey) -> bool:
        tenant = self._tenants.get(key[0])
        room = tenant.rooms.get(key) if tenant else None
        if tenant is None or room is None or room.viewers.pop(viewer, None) is None:
            return False
        room.people_dirty = True
        if not room.viewers:
            del tenant.rooms[key]
        if not tenant.rooms:
            self._tenants.pop(key[0], None)
        return True

    def _room(self, key: RoomKey) -> _Room | None:
        tenant = self._tenants.get(key[0])
        return tenant.rooms.get(key) if tenant else None

    def _mark(self, tenant_id: UUID, what: str, kind: str, row: UUID) -> None:
        room = self._room((tenant_id, kind, row))
        if room is not None and what == "s":
            room.dirty = True
        elif room is not None:
            room.people_dirty = True

    @property
    def _unit_of_work(self) -> UnitOfWork:
        if self._work is None:
            raise RuntimeError("the API has no database configured")
        return self._work

    # ---- states ----------------------------------------------------------------------------------------------- #

    async def _keep_up(self) -> None:
        while True:
            await asyncio.sleep(TICK)
            try:
                for tenant in list(self._tenants.values()):
                    self._look(tenant, time.monotonic())
            except Exception:  # one bad look must not end the loop for everybody
                logger.exception("the live rows were not looked at")

    def _look(self, tenant: _Tenant, now: float) -> None:
        """Start what is due for a tenant, unless the last of it still runs."""
        if tenant.at_work is None or tenant.at_work.done():
            sweep = now >= tenant.next_sweep
            due = [room for room in tenant.rooms.values() if sweep or _is_due(room, now)]
            if sweep:
                tenant.next_sweep = now + SWEEP
            if due:
                tenant.at_work = asyncio.create_task(self._read(tenant, due))
        if self._commands is None or (tenant.people_at_work is not None and not tenant.people_at_work.done()):
            return
        if any(_people_due(room, now) or _beating(room, now) for room in tenant.rooms.values()):
            tenant.people_at_work = asyncio.create_task(self._people(self._commands, tenant, now))

    async def _read(self, tenant: _Tenant, rooms: list[_Room]) -> None:
        by_kind: dict[str, list[_Room]] = {}
        for room in rooms:
            room.dirty = False  # before the read: a hint that comes meanwhile asks for another one
            room.not_before = time.monotonic() + SOON
            by_kind.setdefault(room.topic.kind, []).append(room)
        for kind, all_of_it in by_kind.items():
            for start in range(0, len(all_of_it), ROWS_AT_ONCE):
                part = all_of_it[start : start + ROWS_AT_ONCE]
                try:
                    async with self._readers, asyncio.timeout(READ_WITHIN):
                        found = await self.topics[kind].read(
                            self._unit_of_work, tenant.context, [room.id for room in part]
                        )
                except Exception as error:  # noqa: BLE001 - whatever it is, the rows are read again later
                    self._warn("open rows were not read", error)
                    for room in part:
                        room.dirty = True
                        room.not_before = room.next_read = time.monotonic() + SELDOM
                    continue
                for room in part:
                    self._arrived(room, found.get(room.id))

    def _arrived(self, room: _Room, state: TopicState | None) -> None:
        if state is None:  # deleted by its retention
            room.moving_since = None  # who still joins keeps the room, and no work goes on
            for viewer, entry in list(room.viewers.items()):
                if not entry.let_in:  # `join` answers them
                    entry.missed = True
                    continue
                self.leave(viewer, room.topic.kind, room.id)
                viewer.tell({"type": "gone", "topic": room.name})
        elif self._show(room, state):
            for viewer in room.viewers:
                self._tell_state(viewer, room)

    def _show(self, room: _Room, state: TopicState) -> bool:
        """Keep a state, unless it is older. Whether it is another one than before."""
        before = room.state
        if before is not None and any(new < old for new, old in zip(state.order, before.order, strict=True)):
            return False
        now = time.monotonic()
        goes_on = before is not None and before.order == state.order  # and not a step further
        room.moving_since = (room.moving_since if goes_on and room.moving_since else now) if state.moving else None
        if room.moving_since is not None:
            room.next_read = now + (OFTEN if now - room.moving_since < OFTEN_FOR else SELDOM)
        room.state = state
        return before is None or (state.order, state.payload) != (before.order, before.payload)

    def _tell_state(self, viewer: Viewer, room: _Room) -> None:
        if room.state is not None:
            viewer.tell({"type": "state", "topic": room.name, **room.state.payload, "pace": pace(room.crowd)})

    # ---- people ----------------------------------------------------------------------------------------------- #

    async def _people(self, commands: CommandBatcher, tenant: _Tenant, now: float) -> None:
        """The signs of this process's viewers, then who is there, for each room where it is time."""
        try:
            for key, room in list(tenant.rooms.items()):
                beats = _beating(room, now)
                if beats:
                    news = [entry for _, entry in beats if entry.next_beat == 0.0]
                    for _, entry in beats:
                        entry.next_beat = now + BEAT
                    await asyncio.gather(*(self._beat(commands, key, viewer, entry) for viewer, entry in beats))
                    if news:
                        room.people_dirty = True
                        await self._publish(commands, key[0], f"p:{key[1]}:{key[2]}")
                if _people_due(room, now):
                    room.people_dirty = False
                    room.next_people = now + max(1.0, room.crowd / 20)
                    await self._show_people(commands, tenant, key, room)
        except ValkeyUnavailable as error:
            self._warn("who else is there is not known", error)
            for room in tenant.rooms.values():
                room.people_dirty, room.connections, room.next_people = True, 0, time.monotonic() + SELDOM
                for viewer, entry in room.viewers.items():
                    self._tell_people(viewer, entry, room, None, 0)
        except Exception as error:  # noqa: BLE001 - presence never stops the rest
            self._warn("who else is there was not read", error)

    async def _beat(self, commands: CommandBatcher, key: RoomKey, viewer: Viewer, entry: _Entry) -> None:
        said = json.dumps({"u": viewer.user_id, "at": entry.place, "e": entry.editing}, separators=(",", ":"))
        try:
            await commands.evalsha(_PUT, [_hash(key)], [viewer.id, said, int(PRESENT_FOR * 1000), ENTRIES])
        except ValkeyUnavailable:
            entry.next_beat = 0.0  # said again as soon as Valkey is back
            raise
        if (room := self._room(key)) is None or viewer not in room.viewers:  # it left meanwhile: its goodbye came first
            await commands.run("HDEL", _hash(key), viewer.id)

    async def _show_people(self, commands: CommandBatcher, tenant: _Tenant, key: RoomKey, room: _Room) -> None:
        found = [json.loads(one) for one in await commands.evalsha(_READ, [_hash(key)], [])]
        room.connections = len(found)
        people: dict[str, dict[str, Any]] = {}
        for one in sorted(found, key=lambda one: (not one["e"], one["at"] is None, one["u"])):
            people.setdefault(one["u"], {"user_id": one["u"], "editing": one["e"], "at": one["at"]})
        listed = dict(list(people.items())[: PEOPLE + 1])  # one more: nobody is listed to themselves
        emails = await self._emails(tenant, room.topic, listed)
        shown = [{**one, "email": emails.get(user)} for user, one in listed.items()]
        for viewer, entry in room.viewers.items():
            others = [one for one in shown if one["user_id"] != viewer.user_id][:PEOPLE]
            self._tell_people(viewer, entry, room, others, len(people) - (viewer.user_id in people))

    def _tell_people(
        self, viewer: Viewer, entry: _Entry, room: _Room, people: list[dict[str, Any]] | None, count: int
    ) -> None:
        """`people` None: not known now. Who is not let in yet gets the newest of these from `join`."""
        message = {"type": "presence", "topic": room.name, "people": people, "count": count}
        said = json.dumps(message, sort_keys=True)
        if said != entry.shown:
            entry.shown = said
            if entry.let_in:
                viewer.tell(message)

    async def _emails(self, tenant: _Tenant, topic: LiveTopic, users: Collection[str]) -> dict[str, str | None]:
        now = time.monotonic()
        tenant.emails = {user: known for user, known in tenant.emails.items() if known[1] > now}
        unknown = [user for user in users if user not in tenant.emails]
        if unknown:
            async with self._readers, asyncio.timeout(READ_WITHIN):
                read = await topic.emails(self._unit_of_work, tenant.context, unknown)
            tenant.emails.update({user: (read.get(user), now + KNOWN_FOR) for user in unknown})
        return {user: tenant.emails[user][0] for user in users}

    async def _say_goodbye(self, commands: CommandBatcher, viewer: Viewer, key: RoomKey) -> None:
        with contextlib.suppress(ValkeyUnavailable):  # then the entry ends by itself
            await commands.run("HDEL", _hash(key), viewer.id)
            await self._publish(commands, key[0], f"p:{key[1]}:{key[2]}")

    # ---- between processes ------------------------------------------------------------------------------------ #

    async def _publish(self, commands: CommandBatcher, tenant_id: UUID, hint: str) -> None:
        with contextlib.suppress(ValkeyUnavailable):
            await commands.run("PUBLISH", _channel(tenant_id), hint)

    def _send(self, work: Coroutine[Any, Any, None]) -> None:
        task = asyncio.create_task(work)
        self._sent.add(task)
        task.add_done_callback(self._sent.discard)

    async def _listen(self, client: Redis) -> None:
        """The hints of the tenants that have viewers here. A connection that broke is opened again, and what was
        missed meanwhile is read."""
        while True:
            try:
                async with client.pubsub(ignore_subscribe_messages=True) as channel:
                    heard: set[UUID] = set()
                    while True:
                        wanted = set(self._tenants)
                        if gone := heard - wanted:
                            await channel.unsubscribe(*map(_channel, gone))
                        if new := wanted - heard:
                            await channel.subscribe(*map(_channel, new))
                        heard = wanted
                        for tenant_id in new:  # what changed before this process listened
                            self._mark_all(tenant_id)
                        if not heard:
                            await asyncio.sleep(TICK)
                            continue
                        message = await channel.get_message(timeout=TICK)
                        if message is not None:
                            self._heard(message)
            except Exception as error:  # noqa: BLE001 - whatever it is, this process listens again
                self._warn("changes made in other processes arrive late", error)
                await asyncio.sleep(SELDOM)

    def _mark_all(self, tenant_id: UUID) -> None:
        tenant = self._tenants.get(tenant_id)
        for room in tenant.rooms.values() if tenant else ():
            room.dirty = room.people_dirty = True

    def _heard(self, message: Mapping[str, Any]) -> None:
        with contextlib.suppress(ValueError, IndexError):  # not one of ours
            tenant_id = UUID(message["channel"].decode().split("{")[1].split("}")[0])
            what, kind, row = message["data"].decode().split(":")
            self._mark(tenant_id, what, kind, UUID(row))

    def _warn(self, words: str, error: Exception) -> None:
        now = time.monotonic()
        if now - self._warned_at >= WARN_EVERY:
            self._warned_at = now
            logger.warning(words, extra={"error": type(error).__name__})


def _is_due(room: _Room, now: float) -> bool:
    return (room.dirty and now >= room.not_before) or (room.moving_since is not None and now >= room.next_read)


def _beating(room: _Room, now: float) -> list[tuple[Viewer, _Entry]]:
    """The viewers whose sign is due."""
    return [(viewer, entry) for viewer, entry in room.viewers.items() if now >= entry.next_beat]


def _people_due(room: _Room, now: float) -> bool:
    """Whether to read who is there: after a hint, and without one as often as entries can end."""
    return now >= room.next_people + (0.0 if room.people_dirty else BEAT)


def _hash(key: RoomKey) -> str:
    return f"t:{{{key[0]}}}:live:{key[1]}:{key[2]}"


def _channel(tenant_id: UUID) -> str:
    return f"t:{{{tenant_id}}}:live"
