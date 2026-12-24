import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { filterOf, listEvents, startOf } from "./audit";

const zone = process.env.TZ;
beforeEach(() => {
  process.env.TZ = "America/New_York"; // behind UTC, with days of 23 and 25 hours
});
afterEach(() => {
  if (zone === undefined) delete process.env.TZ;
  else process.env.TZ = zone;
});

describe("the days of the filter", () => {
  it("go from midnight to midnight where the reader is", async () => {
    const fetch = vi.fn((request: Request) =>
      Promise.resolve(Response.json({ items: [], next_cursor: null, url: request.url })),
    );
    vi.stubGlobal("fetch", fetch);
    await listEvents({ from: "2026-03-08", to: "2026-03-08", actor: "a b", target: "t" }, "next");
    const asked = new URL(fetch.mock.calls[0]?.[0].url ?? "").searchParams;
    expect(Object.fromEntries(asked)).toEqual({
      limit: "50",
      cursor: "next",
      from: "2026-03-08T05:00:00.000Z",
      to: "2026-03-09T04:00:00.000Z", // 23 hours later: the clocks went forward
      actor_id: "a b",
      target_id: "t",
    });
  });

  it.each(["2026-02-31", "2026-13-01", "1999-12-31", "2026-1-1", "today", ""])(
    "takes no %j",
    (day) => {
      expect(startOf(day)).toBeUndefined();
    },
  );
});

describe("the filter in the address", () => {
  it("keeps what the API takes, and nothing else", () => {
    expect(
      filterOf({
        from: "2026-12-01",
        to: "soon",
        action: "member.removed",
        actor: 42,
        target: "",
        other: "x",
      }),
    ).toEqual({ from: "2026-12-01", action: "member.removed", actor: "42" });
    expect(filterOf({ action: "Drop table", target: "x".repeat(256) })).toEqual({});
  });
});
