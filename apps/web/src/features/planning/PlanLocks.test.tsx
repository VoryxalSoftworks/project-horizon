/** The locks of a plan inside the app, against an API that keeps the log of edits and refuses as the backend does
 * (`planning/http/locks.py` and `planning/http/edits.py`). */
import { act, cleanup, fireEvent, screen, waitFor, within } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import type { Me } from "../../auth/me";
import { Session } from "../../auth/session";
import { LOCALE_STORAGE_KEY } from "../../i18n/locales";
import { openApp } from "../../test/app";
import { axeViolations } from "../../test/axe";
import { ptBR } from "../../test/intl";
import { apiFor, meFixture } from "../../test/me";
import { fakeProvider, type FakeProvider } from "../../test/provider";
import type { Plan } from "./api";
import type { Edit } from "./edits";
import { answer, plan, planApi, PLAN_ID, rangesOf, type GridQuery } from "./fixtures";
import type { LockRow } from "./locks";

const PAGE = `/plans/${PLAN_ID}`;
const ROOT = `/api/v1/plan-versions/${PLAN_ID}`;
const planner = meFixture({ permissions: ["data.read", "consensus.edit"] });

let provider: FakeProvider;
let session: Session;
let made: Plan;
let edits: Edit[]; // the oldest first
/** What `grid:locks` answers, whatever the locks in force. */
let marks: LockRow[];
/** The queries of `grid:locks`. */
let asked: GridQuery[];
/** The refusals to come, by the end of the path. */
let refusals: Record<string, { code: string; [more: string]: unknown }[]>;
/** `grid:locks` answers only once this is done. */
let held: Promise<void> | undefined;
let pageSize: number;

const applied = () => {
  const waiting = edits.find((edit) => edit.status === "pending");
  return waiting === undefined ? edits.length : waiting.seq - 1;
};
const inForce = () => {
  const gone = new Set(edits.map(({ undoes }) => undoes));
  return edits.filter(({ operation, seq }) => operation === "lock" && !gone.has(seq)).reverse();
};

function add(change: Partial<Edit> = {}): Edit {
  const seq = edits.length + 1;
  const edit: Edit = {
    id: `01a2a8bc-0000-7000-8000-0000000001${String(seq).padStart(2, "0")}`,
    seq,
    base_seq: seq - 1,
    operation: "lock",
    value: 0,
    undoes: null,
    carried_from: null,
    rule: null,
    reference_periods: null,
    basis: null,
    scope: [{ hierarchy: "product", level: 3, codes: ["BEB"] }],
    first: "2027-01-04",
    last: "2027-01-04",
    demand_type: null,
    reason: "Contrato",
    created_by: "user-2",
    created_at: "2026-12-25T14:03:00Z",
    status: "applied",
    series: null,
    delta: null,
    error_code: null,
    ...change,
  };
  edits.push(edit);
  return edit;
}

async function api(request: Request, me: Me): Promise<Response> {
  const { pathname } = new URL(request.url);
  const path = pathname.slice(ROOT.length);
  const refusal = refusals[path.split(/[/:]/).at(-1) ?? ""]?.shift();
  if (refusal?.code === "unreachable") throw new TypeError("no network");
  if (refusal !== undefined) return Response.json(refusal, { status: 409 });
  if (!pathname.startsWith(ROOT) || request.method === "GET") {
    if (path === "/adjustments")
      return Response.json({ items: [...edits].reverse(), next_cursor: null });
    if (path === "/locks") return Response.json({ items: inForce(), next_cursor: null });
    if (pathname === ROOT) return Response.json(made, { headers: { ETag: '"1"' } });
    return planApi(pathname, made) ?? apiFor(me)(request);
  }
  const body = (await request.clone().json()) as Record<string, unknown>;
  if (path === "/grid:query") {
    const found = answer(body as unknown as GridQuery, pageSize);
    return Response.json({ ...found, seq: applied(), pending: applied() < edits.length });
  }
  if (path === "/grid:ranges") return Response.json(rangesOf(body as unknown as GridQuery));
  if (path === "/grid:locks") {
    asked.push(body as unknown as GridQuery);
    await held;
    const { periods } = answer(body as unknown as GridQuery);
    return Response.json({ demand_type: null, periods, rows: marks, seq: applied() });
  }
  return Response.json({ code: "unexpected" }, { status: 500 });
}

function open(path = PAGE, me = planner) {
  provider.api = (request) => api(request, me);
  return openApp(path, session);
}

const row = (name: RegExp | string) => screen.findByRole("row", { name });
const grid = () => screen.getByRole("treegrid");
const bar = () => screen.getByRole("group", { name: ptBR["planning.lock.bar"] });
const press = (key: string) => fireEvent.keyDown(grid(), { key });
/** Goes to the first number of the first row. */
async function toCell() {
  await row(/Bebidas/);
  act(() => {
    grid().focus();
  });
  press("End");
  press("ArrowLeft");
}

beforeEach(() => {
  localStorage.setItem(LOCALE_STORAGE_KEY, "pt-BR");
  provider = fakeProvider();
  session = new Session();
  made = plan;
  edits = [];
  marks = [];
  asked = [];
  refusals = {};
  held = undefined;
  pageSize = 200;
  // jsdom has no layout: without a size, nothing is on screen.
  vi.spyOn(Element.prototype, "clientHeight", "get").mockReturnValue(600);
  vi.spyOn(Element.prototype, "clientWidth", "get").mockReturnValue(1200);
});

afterEach(() => {
  cleanup();
  session.close();
  localStorage.clear();
  vi.restoreAllMocks();
});

describe("the marks", () => {
  it.each(["", "?ranges=true"])(
    "marks cells that are locked in whole and in part, without colour%s",
    async (search) => {
      add();
      marks = [
        { code: "BEB", locked: [12, 3], partly: [0, 0] },
        { code: "LIM", locked: [0, 2], partly: [3, 1] },
      ];
      open(`${PAGE}${search}`);
      const first = await screen.findByRole(
        "gridcell",
        { name: /1\.500.*, travada$/ },
        { timeout: 4000 },
      );
      expect(first.querySelector("[data-lock=whole]")).not.toBeNull();
      expect(first).toHaveClass("bg-locked");
      const part = screen.getByRole("gridcell", { name: /, 3 de 12 séries travadas$/ });
      expect(part.querySelector("[data-lock=part]")).not.toBeNull();
      expect(part).not.toHaveClass("bg-locked");
      expect(
        screen.getByRole("gridcell", { name: /, 3 de 12 séries com trava em parte do período$/ }),
      ).toBeInTheDocument();
      expect(
        screen.getByRole("gridcell", { name: /, 2 de 12 séries travadas, e mais 1 em parte/ }),
      ).toBeInTheDocument();
      expect(await axeViolations()).toEqual([]);

      await toCell();
      expect(bar()).toHaveTextContent(/^Bebidas, 04\/01\/2027: travada$/);
      press("Home");
      expect(bar()).toHaveTextContent(/^Bebidas: com travas em 2 de 2 períodos$/);
    },
  );

  it("asks for no locks when the version has none", async () => {
    open();
    await toCell();
    await waitFor(() => {
      expect(bar()).toHaveTextContent(ptBR["planning.lock.none"]);
    });
    expect(asked).toEqual([]);
  });

  it("shows the numbers without waiting for the locks, and no cell as free before they are read", async () => {
    add();
    marks = [{ code: "BEB", locked: [12, 0], partly: [0, 0] }];
    let release = () => {};
    held = new Promise((resolve) => {
      release = resolve;
    });
    open();
    await toCell();
    await waitFor(() => {
      expect(asked).toHaveLength(1);
    });
    expect(within(grid()).getByText("1.500")).toBeInTheDocument();
    expect(bar()).toHaveTextContent(ptBR["planning.lock.reading"]);
    expect(screen.queryByText(ptBR["planning.lock.none"])).not.toBeInTheDocument();
    expect(within(grid()).getAllByText("…").length).toBeGreaterThan(0);
    release();
    await waitFor(() => {
      expect(bar()).toHaveTextContent(/: travada$/);
    });
    press("End");
    expect(bar()).toHaveTextContent(ptBR["planning.lock.none"]);
  });

  it("asks only for the rows in sight", async () => {
    add();
    pageSize = 100;
    const rows = "channel.1";
    open(`${PAGE}?rows=${rows}`);
    await row(/W-1$|W-1 /);
    await waitFor(() => {
      expect(asked).toHaveLength(1);
    });
    act(() => {
      grid().focus();
    });
    fireEvent.keyDown(grid(), { key: "End", ctrlKey: true });
    press("Enter");
    await waitFor(() => {
      expect(asked).toHaveLength(2);
    });
    expect(asked.map(({ cursor }) => cursor)).toEqual([undefined, "100"]);
  });

  it.each(["locks", "grid:locks"])("says when %s could not be read", async (path) => {
    add();
    marks = [{ code: "BEB", locked: [12, 0], partly: [0, 0] }];
    // Both end in "locks": the list is asked first.
    refusals.locks = [{ code: "serving_unavailable" }];
    if (path === "grid:locks") refusals.locks = [];
    const refuseMarks = path === "grid:locks";
    provider.api = (request) => {
      if (refuseMarks && request.url.endsWith("grid:locks") && asked.length === 0) {
        asked.push({ rows: [] } as unknown as GridQuery);
        return Promise.resolve(Response.json({ code: "serving_unavailable" }, { status: 503 }));
      }
      return api(request, planner);
    };
    openApp(PAGE, session);
    await screen.findByText(ptBR["planning.lock.unread"]);
    await toCell();
    expect(bar()).toHaveTextContent(ptBR["planning.lock.failed"]);
    expect(within(grid()).getAllByText("?").length).toBeGreaterThan(0);
    fireEvent.click(screen.getByRole("button", { name: ptBR["common.retry"] }));
    await waitFor(() => {
      expect(bar()).toHaveTextContent(/: travada$/);
    });
    expect(screen.queryByText(ptBR["planning.lock.unread"])).not.toBeInTheDocument();
  });
});
