/** A plan that others change and look at while it is open (issue #109): the server's side of the socket is the test. */
import { act, cleanup, fireEvent, screen, waitFor, within } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { Session } from "../../auth/session";
import { LOCALE_STORAGE_KEY } from "../../i18n/locales";
import { live } from "../../lib/live";
import { openApp } from "../../test/app";
import { axeViolations } from "../../test/axe";
import { apiFor, meFixture } from "../../test/me";
import { fakeProvider, type FakeProvider } from "../../test/provider";
import { FakeSocket } from "../../test/socket";
import type { Plan } from "./api";
import type { Edit } from "./edits";
import { answer, plan, planApi, PLAN_ID, type GridQuery } from "./fixtures";
import { placeKey } from "./useLivePlan";

const ROOT = `/api/v1/plan-versions/${PLAN_ID}`;
const TOPIC = `plan_version:${PLAN_ID}`;
const planner = meFixture({ permissions: ["data.read", "consensus.edit"] });
const CELL = { path: [{ hierarchy: "product", level: 3, code: "BEB" }], start: "2027-01-04" };

let provider: FakeProvider;
let session: Session;
let made: Plan;
let edits: Edit[]; // the oldest first
let lists: number;
let queries: number;
let reviews: number;
let sent: { path: string; body: Record<string, unknown> }[];

const settled = () => edits.filter((edit) => edit.status !== "pending").length;

function add(change: Partial<Edit> = {}): Edit {
  const seq = edits.length + 1;
  const edit: Edit = {
    id: `01a2a8bc-0000-7000-8000-0000000001${String(seq).padStart(2, "0")}`,
    seq,
    base_seq: seq - 1,
    operation: "delta",
    value: 100,
    undoes: null,
    carried_from: null,
    rule: "proportional",
    reference_periods: null,
    basis: "consensus",
    scope: [{ hierarchy: "product", level: 3, codes: ["BEB"] }],
    first: "2027-01-04",
    last: "2027-01-04",
    demand_type: null,
    reason: "Campanha",
    created_by: "user-2",
    created_at: "2026-12-25T14:03:00Z",
    status: "applied",
    series: 10,
    delta: 100,
    error_code: null,
    ...change,
  };
  edits.push(edit);
  return edit;
}

async function api(request: Request): Promise<Response> {
  const { pathname } = new URL(request.url);
  const path = pathname.slice(ROOT.length);
  if (pathname === `${ROOT}/adjustments` && request.method === "GET") {
    lists += 1;
    return Response.json({ items: [...edits].reverse(), next_cursor: null });
  }
  if (pathname === `${ROOT}/demand-review`) reviews += 1;
  if (pathname === ROOT) return Response.json(made, { headers: { ETag: '"1"' } });
  if (pathname === `${ROOT}/grid:query`) {
    queries += 1;
    const found = answer((await request.json()) as GridQuery);
    const total = 1500.4 + 100 * settled();
    const rows = found.rows.map((row) =>
      row.code === "BEB" ? { ...row, consensus: [total, 0.05] } : row,
    );
    return Response.json({ ...found, rows, seq: settled(), pending: settled() < edits.length });
  }
  if (pathname.startsWith(ROOT) && request.method === "POST" && path.startsWith("/adjustments")) {
    const body = (await request.json()) as Record<string, unknown>;
    sent.push({ path, body });
    const others = [...edits].reverse();
    const before = 1500.4 + 100 * settled();
    if (path === "/adjustments:preview")
      return Response.json({
        seq: settled(),
        before,
        after: body.value,
        statistical: 1500.4,
        locked: 0,
        basis: "consensus",
        series: 12,
        series_locked: 0,
        series_partly_locked: 0,
        series_changed: 10,
        series_at_zero: 0,
        series_from_zero: 0,
        series_to_zero: 0,
        bucket: "week",
        others,
      });
    if (Number(body.base_seq) < edits.length)
      return Response.json(
        { code: "adjustment_stale", current: before, seq: settled(), adjustments: others },
        { status: 409 },
      );
    const edit = add({ operation: "set_total", value: Number(body.value), status: "pending" });
    Object.assign(edit, { created_by: planner.user_id });
    return Response.json({ ...edit, unseen: [] }, { status: 202 });
  }
  return planApi(pathname, made) ?? apiFor(planner)(request);
}

/** The server tells how the plan is now. */
const tell = (change: Record<string, unknown> = {}) => {
  act(() => {
    FakeSocket.last.say({
      type: "state",
      topic: TOPIC,
      seq: edits.length,
      settled: settled(),
      status: made.status,
      reviewed_at: null,
      pace: 0,
      ...change,
    });
  });
};
const people = (found: unknown[] | null, count = found?.length ?? 0) => {
  act(() => {
    FakeSocket.last.say({ type: "presence", topic: TOPIC, people: found, count });
  });
};
const ana = { user_id: "user-2", email: "ana@example.test", editing: false, at: null };

const grid = () => screen.getByRole("treegrid");
const cell = () =>
  within(within(grid()).getByRole("row", { name: /Bebidas/ })).getAllByRole("gridcell")[1];
const goTo = () => {
  const found = cell();
  if (found !== undefined) fireEvent.click(found);
};
const press = (key: string) => fireEvent.keyDown(grid(), { key });

async function open(first: Record<string, unknown> = {}) {
  provider.api = api;
  openApp(`/plans/${PLAN_ID}`, session);
  await screen.findByRole("row", { name: /Bebidas/ });
  await waitFor(() => {
    expect(FakeSocket.all).not.toHaveLength(0);
  });
  await connect(first);
}

async function connect(first: Record<string, unknown> = {}) {
  act(() => {
    FakeSocket.last.open();
  });
  await waitFor(() => {
    expect(FakeSocket.last.of("authenticate")).toHaveLength(1);
  });
  act(() => {
    FakeSocket.last.say({ type: "ready", ends_in: 300 });
  });
  expect(FakeSocket.last.of("subscribe")).toEqual([{ type: "subscribe", topic: TOPIC }]);
  tell(first);
}

beforeEach(() => {
  localStorage.setItem(LOCALE_STORAGE_KEY, "en");
  vi.stubGlobal("WebSocket", FakeSocket);
  FakeSocket.all = [];
  provider = fakeProvider();
  session = new Session();
  [made, edits, sent, lists, queries, reviews] = [plan, [], [], 0, 0, 0];
  // jsdom has no layout: without a size, nothing is on screen.
  vi.spyOn(Element.prototype, "clientHeight", "get").mockReturnValue(600);
  vi.spyOn(Element.prototype, "clientWidth", "get").mockReturnValue(1200);
});

afterEach(() => {
  cleanup();
  live.stop(); // the tab's one, which the next test would find open
  localStorage.clear();
});

describe("the changes of others", () => {
  it("reach the table by themselves, and nothing is read before there is one", async () => {
    await open();
    await act(() => new Promise((done) => setTimeout(done, 50)));
    const before = [lists, queries];
    tell(); // the same state again
    await act(() => new Promise((done) => setTimeout(done, 50)));
    expect([lists, queries]).toEqual(before);
    add();
    tell();
    await waitFor(() => {
      expect(cell()).toHaveTextContent("1,600");
    });
    expect([lists, queries]).toEqual(before.map((times) => times + 1)); // once each
    expect(await screen.findByText(/1 edit by other people has come in/)).toHaveAttribute(
      "role",
      "status",
    );
  });

  it("that came together are read once", async () => {
    await open();
    const before = queries;
    for (let edit = 0; edit < 5; edit += 1) {
      add();
      tell({ pace: 0.1 });
    }
    await waitFor(() => {
      expect(cell()).toHaveTextContent("2,000");
    });
    expect(queries - before).toBeLessThanOrEqual(2);
    expect(screen.getByText(/5 edits by other people have come in/)).toBeInTheDocument();
  });

  it("that were missed while there was no connection are caught up, once", async () => {
    await open();
    act(() => {
      FakeSocket.last.end(1006);
    });
    add();
    add();
    expect(cell()).toHaveTextContent("1,500");
    await waitFor(
      () => {
        expect(FakeSocket.all).toHaveLength(2);
      },
      { timeout: 2000 },
    );
    const before = queries;
    await connect();
    await waitFor(() => {
      expect(cell()).toHaveTextContent("1,700");
    });
    expect(queries).toBe(before + 1);
  });

  it("to the plan's state change what can be done with it", async () => {
    await open();
    press("ArrowRight");
    expect(screen.getByRole("button", { name: "Lock" })).toBeInTheDocument();
    made = { ...made, status: "in_review" };
    tell();
    await waitFor(() => {
      expect(screen.queryByRole("button", { name: "Lock" })).not.toBeInTheDocument();
    });
  });

  it("to the demand review are read, once", async () => {
    await open();
    await act(() => new Promise((done) => setTimeout(done, 50)));
    const before = reviews;
    tell({ reviewed_at: "2026-12-28T12:00:00Z" });
    tell({ reviewed_at: "2026-12-28T12:00:00Z" });
    await waitFor(() => {
      expect(reviews).toBe(before + 1);
    });
  });

  it("to the demand review before the first word of the socket are read too", async () => {
    await open({ reviewed_at: "2026-12-28T12:00:00Z" });
    await waitFor(() => {
      expect(reviews).toBe(2);
    });
  });

  it("never slip under a dialog that is open: it says so, and the API refuses the total that was not seen", async () => {
    await open();
    goTo();
    press("5");
    fireEvent.keyDown(screen.getByRole("textbox", { name: /New total/ }), { key: "Enter" });
    const dialog = await screen.findByRole("dialog");
    await waitFor(() => {
      expect(within(dialog).getByText("Total now").nextSibling).toHaveTextContent("1,500.4");
    });
    add();
    tell();
    expect(
      await within(dialog).findByText(/Someone changed the plan while this was open/),
    ).toBeInTheDocument();
    await waitFor(() => {
      expect(queries).toBeGreaterThan(1); // the table behind it is new
    });
    fireEvent.change(within(dialog).getByRole("textbox", { name: "Reason" }), {
      target: { value: "x" },
    });
    fireEvent.click(within(dialog).getByRole("button", { name: "Confirm edit" }));
    expect(await within(dialog).findByText(/and nothing was saved/)).toBeInTheDocument();
    expect(sent.find(({ path }) => path === "/adjustments")?.body.base_seq).toBe(0);
    expect(edits).toHaveLength(1);
  });
});

describe("the others", () => {
  it("are listed with what they do, and marked on their cell in words too", async () => {
    await open();
    people(
      [
        { ...ana, editing: true, at: CELL },
        { user_id: "user-3", email: null, editing: false, at: null },
      ],
      9,
    );
    const list = screen.getByRole("list", { name: "Others with this plan open" });
    expect(
      within(list)
        .getAllByRole("listitem")
        .map((one) => one.textContent),
    ).toEqual(["ana@example.test (editing)", "Another person", "and 7 more people"]);
    expect(cell()).toHaveTextContent("ana@example.test is editing here");
    expect(cell()?.querySelector("[data-people=editing]")).toHaveTextContent("A ✎");
    expect(await axeViolations()).toEqual([]);
    people([ana]);
    expect(cell()).not.toHaveTextContent("ana@example.test");
    people(null);
    expect(
      screen.queryByRole("list", { name: "Others with this plan open" }),
    ).not.toBeInTheDocument();
  });

  it("are told where the person is once they go somewhere, and when they type", async () => {
    await open();
    await act(() => new Promise((done) => setTimeout(done, 1100)));
    expect(FakeSocket.last.of("presence")).toEqual([]);
    goTo();
    await waitFor(
      () => {
        expect(FakeSocket.last.of("presence").at(-1)).toMatchObject({ at: CELL, editing: false });
      },
      { timeout: 2000 },
    );
    press("F2");
    await waitFor(
      () => {
        expect(FakeSocket.last.of("presence").at(-1)).toMatchObject({ at: CELL, editing: true });
      },
      { timeout: 2000 },
    );
    expect(FakeSocket.last.of("presence")).toHaveLength(2);
  });

  it("are gone from the page while there is no connection", async () => {
    await open();
    people([ana]);
    expect(screen.getByText("ana@example.test")).toBeInTheDocument();
    act(() => {
      FakeSocket.last.end(1006);
    });
    expect(screen.queryByText("ana@example.test")).not.toBeInTheDocument();
  });
});

describe("the place of a cell", () => {
  it("is the same whatever rows it is in", () => {
    const category = { hierarchy: "product", level: 3, code: "BEB" };
    const family = { hierarchy: "product", level: 2, code: "REF" };
    const state = { hierarchy: "location", level: 2, code: "SP" };
    const start = "2027-01-04";
    expect(placeKey({ path: [category, family, state], start })).toBe(
      placeKey({ path: [state, family], start }),
    );
    expect(placeKey({ path: [family], start })).not.toBe(placeKey({ path: [category], start }));
    expect(placeKey({ path: [family], start })).not.toBe(placeKey({ path: [family], start: null }));
    const none = { ...family, code: null }; // the series of the category that are in no family
    expect(placeKey({ path: [category, none], start })).not.toBe(placeKey({ path: [none], start }));
  });
});
