import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { FakeSocket } from "../test/socket";
import {
  AWAY_MS,
  Live,
  LOST_AFTER_MS,
  RENEW_BEFORE_MS,
  SAY_EVERY_MS,
  type LiveTopic,
} from "./live";

const ENDS_IN = 300;
let tokens: number;
let live: Live;
let heard: LiveTopic[];
let stop: () => void;

const settle = () => vi.advanceTimersByTimeAsync(0);
const state = (seq: number) => ({ type: "state", topic: "row:1", seq });

/** The socket opens, and the server takes its token. */
async function welcome(socket = FakeSocket.last) {
  socket.open();
  await settle();
  socket.say({ type: "ready", ends_in: ENDS_IN });
  return socket;
}

beforeEach(() => {
  vi.useFakeTimers();
  vi.spyOn(Math, "random").mockReturnValue(1);
  vi.stubGlobal("WebSocket", FakeSocket);
  FakeSocket.all = [];
  tokens = 0;
  heard = [];
  live = new Live({
    url: "ws://test/events",
    token: () => {
      tokens += 1;
      return Promise.resolve(`token-${String(tokens)}`);
    },
  });
  stop = live.follow("row:1", (now) => heard.push(now));
});

afterEach(() => {
  stop();
  vi.runOnlyPendingTimers();
  vi.useRealTimers();
});

describe("the socket of the tab", () => {
  it("says who it is before anything else, and never in the address", async () => {
    const socket = FakeSocket.last;
    expect(socket.url).toBe("ws://test/events");
    socket.open();
    await settle();
    expect(socket.sent).toEqual([{ type: "authenticate", token: "token-1" }]);
    socket.say({ type: "ready", ends_in: ENDS_IN });
    expect(socket.sent.slice(1)).toEqual([{ type: "subscribe", topic: "row:1" }]);
    socket.say(state(3));
    expect(heard.at(-1)).toMatchObject({ connected: true, state: { seq: 3 } });
  });

  it("is one for every topic, and goes when nobody follows any", async () => {
    const socket = await welcome();
    const other = live.follow("row:2", () => undefined);
    expect(FakeSocket.all).toHaveLength(1);
    expect(socket.of("subscribe").map(({ topic }) => topic)).toEqual(["row:1", "row:2"]);
    other();
    expect(socket.of("unsubscribe")).toEqual([{ type: "unsubscribe", topic: "row:2" }]);
    stop();
    const again = live.follow("row:1", () => undefined); // a page that goes from one plan to another
    await vi.advanceTimersByTimeAsync(5000);
    expect(socket.readyState).toBe(1);
    again();
    await vi.advanceTimersByTimeAsync(5000);
    expect(socket.readyState).toBe(3);
    expect(FakeSocket.all).toHaveLength(1);
  });

  it("comes back after it broke, each time later, and follows again", async () => {
    (await welcome()).say(state(3));
    FakeSocket.last.end(1006);
    expect(heard.at(-1)).toEqual({ connected: false, people: null, count: 0 });
    for (const wait of [1000, 2000, 4000]) {
      const before = FakeSocket.all.length;
      await vi.advanceTimersByTimeAsync(wait - 1);
      expect(FakeSocket.all).toHaveLength(before);
      await vi.advanceTimersByTimeAsync(1);
      expect(FakeSocket.all).toHaveLength(before + 1);
      if (wait < 4000) FakeSocket.last.end(1006);
    }
    const socket = await welcome();
    expect(socket.of("subscribe")).toHaveLength(1);
    socket.say(state(7));
    expect(heard.at(-1)?.state).toMatchObject({ seq: 7 });
  });

  it("gives up one that was lost without a word", async () => {
    const socket = await welcome();
    socket.say(state(3));
    socket.close = () => undefined; // nobody is there to answer
    await vi.advanceTimersByTimeAsync(ENDS_IN * 1000 + LOST_AFTER_MS);
    expect(heard.at(-1)?.connected).toBe(false);
    window.dispatchEvent(new Event("keydown"));
    await vi.advanceTimersByTimeAsync(1000);
    expect(FakeSocket.all).toHaveLength(2);
    await welcome();
    window.dispatchEvent(new Event("offline"));
    expect(FakeSocket.last.readyState).toBe(3);
  });

  it("waits longer each time also when people are told before a state that fails", async () => {
    for (const wait of [1000, 2000, 4000]) {
      const socket = await welcome();
      socket.say({ type: "presence", topic: "row:1", people: null, count: 0 });
      socket.end(1013);
      const before = FakeSocket.all.length;
      await vi.advanceTimersByTimeAsync(wait - 1);
      expect(FakeSocket.all).toHaveLength(before);
      await vi.advanceTimersByTimeAsync(1);
    }
  });

  it("does not come back when the server never takes what it says", async () => {
    (await welcome()).end(4400);
    await vi.advanceTimersByTimeAsync(120_000);
    expect(FakeSocket.all).toHaveLength(1);
  });

  it("gets a newer token while the person is there", async () => {
    const socket = await welcome();
    await vi.advanceTimersByTimeAsync(ENDS_IN * 1000 - RENEW_BEFORE_MS - 1000);
    window.dispatchEvent(new Event("pointermove"));
    await vi.advanceTimersByTimeAsync(1000);
    expect(socket.of("authenticate").map(({ token }) => token)).toEqual(["token-1", "token-2"]);
  });

  it("lets an idle person's session go idle, and comes back with them", async () => {
    const socket = await welcome();
    await vi.advanceTimersByTimeAsync(AWAY_MS);
    socket.end(4401); // its token ended
    const asked = tokens;
    await vi.advanceTimersByTimeAsync(10 * AWAY_MS);
    expect([tokens, FakeSocket.all.length]).toEqual([asked, 1]);
    window.dispatchEvent(new Event("keydown"));
    expect(FakeSocket.all).toHaveLength(2);
  });

  it("says where the person is once a second at most, and again to a new socket", async () => {
    const socket = await welcome();
    for (let cell = 1; cell <= 5; cell += 1) live.move("row:1", { cell }, false);
    await vi.advanceTimersByTimeAsync(SAY_EVERY_MS);
    live.move("row:1", { cell: 5 }, false); // the same place
    await vi.advanceTimersByTimeAsync(SAY_EVERY_MS);
    const place = { type: "presence", topic: "row:1", at: { cell: 5 }, editing: false };
    expect(socket.of("presence")).toEqual([place]);
    socket.end(1006);
    await vi.advanceTimersByTimeAsync(1000);
    expect((await welcome()).of("presence")).toEqual([place]);
  });
});
