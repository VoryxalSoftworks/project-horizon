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
import type { Edit, Preview } from "./edits";
import { answer, plan, planApi, PLAN_ID, rangesOf, type GridQuery } from "./fixtures";
import type { LockRow } from "./locks";
import { LONG_MS } from "./useEdits";

const PAGE = `/plans/${PLAN_ID}`;
const ROOT = `/api/v1/plan-versions/${PLAN_ID}`;
const planner = meFixture({ permissions: ["data.read", "consensus.edit"] });

const viewer = meFixture({ permissions: ["data.read"] });

interface Sent {
  path: string;
  key: string | null;
  body: Record<string, unknown>;
}

let provider: FakeProvider;
let session: Session;
let made: Plan;
let edits: Edit[]; // the oldest first
let sent: Sent[];
/** The next event is made, and its answer is lost. */
let lost: boolean;
/** What a preview says that is not in every one. */
let says: Partial<Preview>;
/** The API applies an event as it is made. */
let quick: boolean;
/** What `grid:locks` answers, whatever the locks in force. */
let marks: LockRow[];
/** The queries of `grid:locks`. */
let asked: GridQuery[];
/** The refusals to come, by the end of the path. */
let refusals: Record<string, { code: string; [more: string]: unknown }[]>;
/** `grid:locks` answers only once this is done. */
let held: Promise<void> | undefined;
let pageSize: number;
/** What `locks:query` answers, and the cells that it was asked about. */
let holds: () => Edit[] | Promise<Edit[]>;
let cells: Record<string, unknown>[];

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
  if (path === "/grid:comments") return Response.json({ periods: [], rows: [] });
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
  if (path === "/locks:query") {
    cells.push(body);
    return Response.json({ demand_type: null, items: await holds() });
  }
  const key = request.headers.get("Idempotency-Key");
  const again = sent.some((one) => one.key !== null && one.key === key);
  sent.push({ path, key, body });
  if (made.status !== "draft")
    return Response.json({ code: "plan_version_wrong_state" }, { status: 409 });
  if (path === "/adjustments:preview")
    return Response.json({
      seq: applied(),
      before: 1500,
      after: body.value,
      statistical: 1500,
      locked: 1250,
      basis: "consensus",
      series: 12,
      series_locked: 4,
      series_partly_locked: 1,
      series_changed: 8,
      series_at_zero: 0,
      series_from_zero: 0,
      series_to_zero: 0,
      bucket: "week",
      others: [],
      ...says,
    });
  if (again) return Response.json(edits.at(-1), { status: 202 });
  const unlock = /^\/locks\/(.+):unlock$/.exec(path);
  let change: Partial<Edit>;
  if (unlock !== null) {
    const lock = inForce().find(({ id }) => id === unlock[1]);
    if (lock === undefined) return Response.json({ code: "invalid_adjustment" }, { status: 422 });
    change = { ...lock, id: `${lock.id}0`, operation: "unlock", undoes: lock.seq };
  } else {
    const adjustments = edits.filter(
      ({ operation, seq }) => operation === "set_total" && seq > Number(body.base_seq),
    );
    if (adjustments.length > 0)
      return Response.json(
        { code: "adjustment_stale", current: 1800, seq: applied(), adjustments },
        { status: 409 },
      );
    const { scope, first, last } = body as Partial<Edit>;
    change = {
      scope,
      first: first ?? "2027-01-04",
      last: last ?? "2027-01-11",
    };
  }
  delete change.seq;
  const edit = add({
    ...change,
    created_by: me.user_id,
    reason: String(body.reason),
    status: quick ? "applied" : "pending",
  });
  if (lost) {
    lost = false;
    throw new TypeError("the answer was lost");
  }
  return Response.json(edit, { status: 202 });
}

function open(path = PAGE, me = planner) {
  provider.api = (request) => api(request, me);
  return openApp(path, session);
}

const row = (name: RegExp | string) => screen.findByRole("row", { name });
const grid = () => screen.getByRole("treegrid");
const bar = () => screen.getByRole("group", { name: ptBR["planning.lock.bar"] });
/** What the bar says of the current cell. */
const barSays = () => bar().querySelector("p");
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

const dialog = () => screen.findByRole("dialog");
const form = () => within(screen.getByRole("dialog"));
function send(reason: string, action = ptBR["planning.lock.do"]) {
  fireEvent.change(form().getByRole("textbox"), { target: { value: reason } });
  fireEvent.click(form().getByRole("button", { name: action }));
}
const closed = () =>
  waitFor(() => {
    expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
  });
const said = (id: keyof typeof ptBR) => screen.findByText(ptBR[id], {}, { timeout: 4000 });
const locksCard = () => screen.findByRole("region", { name: ptBR["planning.locks.title"] });
const BEB = { hierarchy: "product" as const, level: 3, codes: ["BEB"] };
const marked = (name = /: travada$/) =>
  waitFor(() => {
    expect(barSays()).toHaveTextContent(name);
  });

beforeEach(() => {
  localStorage.setItem(LOCALE_STORAGE_KEY, "pt-BR");
  provider = fakeProvider();
  session = new Session();
  made = plan;
  edits = [];
  sent = [];
  lost = false;
  quick = true;
  says = {};
  marks = [];
  asked = [];
  refusals = {};
  held = undefined;
  pageSize = 200;
  holds = inForce;
  cells = [];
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

/** The buttons of the bar that change a lock: the one of the comments is always there. */
const locking = () =>
  within(bar())
    .getAllByRole("button")
    .map(({ textContent }) => textContent)
    .filter((name) => name !== ptBR["planning.comment.title"]);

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
      expect(barSays()).toHaveTextContent(/^Bebidas, 04\/01\/2027: travada$/);
      press("Home");
      expect(barSays()).toHaveTextContent(/^Bebidas: com travas em 2 de 2 períodos$/);
    },
  );

  it("asks for no locks when the version has none", async () => {
    open();
    await toCell();
    await waitFor(() => {
      expect(barSays()).toHaveTextContent(ptBR["planning.lock.none"]);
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
    expect(barSays()).toHaveTextContent(ptBR["planning.lock.reading"]);
    expect(screen.queryByText(ptBR["planning.lock.none"])).not.toBeInTheDocument();
    expect(within(grid()).getAllByText("…").length).toBeGreaterThan(0);
    release();
    await waitFor(() => {
      expect(barSays()).toHaveTextContent(/: travada$/);
    });
    press("End");
    expect(barSays()).toHaveTextContent(ptBR["planning.lock.none"]);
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
    expect(barSays()).toHaveTextContent(ptBR["planning.lock.failed"]);
    expect(within(grid()).getAllByText("?").length).toBeGreaterThan(0);
    fireEvent.click(screen.getByRole("button", { name: ptBR["common.retry"] }));
    await waitFor(() => {
      expect(barSays()).toHaveTextContent(/: travada$/);
    });
    expect(screen.queryByText(ptBR["planning.lock.unread"])).not.toBeInTheDocument();
  });
});

describe("locking", () => {
  it("locks a cell with a reason, by keyboard alone, and both lists show it", async () => {
    open();
    await toCell();
    press("l");
    expect(await dialog()).toHaveAccessibleDescription(/^Bebidas, 04\/01\/2027\./);
    expect(form().getByText(ptBR["planning.lock.keeps"]).nextElementSibling).toHaveTextContent(
      "1.500,4",
    );
    expect(form().getByRole("textbox")).toHaveFocus();
    expect(await axeViolations()).toEqual([]);
    send("  ");
    expect(form().getByText(ptBR["planning.edit.reasonMissing"])).toBeInTheDocument();
    expect(sent).toEqual([]);

    marks = [{ code: "BEB", locked: [12, 0], partly: [0, 0] }];
    send("Contrato assinado");
    await closed();
    expect(grid()).toHaveFocus();
    expect(sent).toEqual([
      {
        path: "/locks",
        key: expect.any(String) as string,
        body: {
          scope: [BEB],
          first: "2027-01-04",
          last: "2027-01-04",
          base_seq: 0,
          reason: "Contrato assinado",
        },
      },
    ]);
    await said("planning.lock.done");
    await marked();
    expect(within(await locksCard()).getByText("Contrato assinado")).toBeInTheDocument();
    const log = within(screen.getByRole("region", { name: ptBR["planning.edits.title"] }));
    expect(log.getByText(ptBR["planning.edits.lock"])).toBeInTheDocument();

    press("u");
    await dialog();
    expect(form().getByText(/Contrato assinado/)).toBeInTheDocument();
    send("Contrato mudou", ptBR["planning.unlock.do"]);
    await closed();
    expect(grid()).toHaveFocus();
    await said("planning.unlock.done");
    await marked(/: sem trava$/);
    expect(log.getByText("Destrava a trava 1")).toBeInTheDocument();
    expect(
      screen.queryByRole("region", { name: ptBR["planning.locks.title"] }),
    ).not.toBeInTheDocument();
  });

  it("locks a whole row from its name, in the periods and the filters of the view", async () => {
    const filters = encodeURIComponent(JSON.stringify({ "location.2": ["SP"] }));
    open(`${PAGE}?first=2027-01-04&filters=${filters}`);
    await row(/Bebidas/);
    press("Home");
    fireEvent.click(within(bar()).getByRole("button", { name: ptBR["planning.lock.do"] }));
    expect(await dialog()).toHaveAccessibleDescription(/^Bebidas, 04\/01\/2027 a 11\/01\/2027\./);
    expect(form().getByText(ptBR["planning.lock.narrowed"])).toBeInTheDocument();
    send("Ano fechado");
    await closed();
    expect(sent[0]?.body).toEqual({
      scope: [BEB, { hierarchy: "location", level: 2, codes: ["SP"] }],
      first: "2027-01-04",
      base_seq: 0,
      reason: "Ano fechado",
    });
  });

  it("a lock over a newer edit shows it first", async () => {
    open();
    await toCell();
    press("L");
    await dialog();
    add({ operation: "set_total", value: 1800, rule: "proportional", reason: "Promoção" });
    send("Contrato");
    const warning = await form().findByRole("alert");
    expect(warning).toHaveTextContent(ptBR["planning.lock.stale"]);
    expect(warning).toHaveFocus();
    expect(form().getByText(ptBR["planning.edit.saw"]).nextElementSibling).toHaveTextContent(
      "1.500,4",
    );
    expect(form().getByText(ptBR["planning.edit.before"]).nextElementSibling).toHaveTextContent(
      "1.800",
    );
    expect(form().getByText(/Promoção/)).toBeInTheDocument();
    send("Contrato", ptBR["planning.lock.confirmOver"]);
    await closed();
    const [before, after] = sent;
    expect([before?.body.base_seq, after?.body.base_seq]).toEqual([0, 1]);
    expect(after?.key).not.toBe(before?.key);
  });

  it("waits for a newer edit that is still being applied", async () => {
    open();
    await toCell();
    press("l");
    await dialog();
    const edit = add({ operation: "set_total", value: 1800, rule: "equal", status: "pending" });
    send("Contrato");
    await form().findByText(ptBR["planning.lock.waiting"]);
    const button = form().getByRole("button", { name: ptBR["planning.lock.confirmOver"] });
    expect(button).toHaveAttribute("aria-disabled", "true");
    edit.status = "applied";
    await waitFor(
      () => {
        expect(button).toHaveAttribute("aria-disabled", "false");
      },
      { timeout: 4000 },
    );
    expect(form().getByRole("textbox")).toHaveValue("Contrato");
  });

  it("a repeated request locks once", async () => {
    open();
    await toCell();
    press("l");
    await dialog();
    lost = true;
    send("Contrato");
    await form().findByText(ptBR["planning.edit.unknown"]);
    fireEvent.click(form().getByRole("button", { name: ptBR["planning.lock.do"] }));
    await closed();
    expect(edits).toHaveLength(1);
    expect(sent[1]).toEqual(sent[0]);
  });

  it.each([
    ["too_many_locks", "planning.error.too_many_locks"],
    ["invalid_adjustment", "planning.lock.nothing"],
  ] as const)("says why a lock was refused: %s", async (code, words) => {
    open();
    await toCell();
    await marked(/sem trava/);
    press("l");
    await dialog();
    refusals.locks = [{ code }];
    send("Contrato");
    expect(await form().findByRole("alert")).toHaveTextContent(ptBR[words]);
  });

  it("the letters do nothing in the field of a cell", async () => {
    open();
    await toCell();
    press("F2");
    const field = await screen.findByRole("textbox");
    fireEvent.keyDown(field, { key: "l" });
    fireEvent.keyDown(field, { key: "u" });
    expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
    expect(field).toHaveFocus();
  });

  it("without `consensus.edit` the locks are only read", async () => {
    add();
    marks = [{ code: "BEB", locked: [12, 0], partly: [0, 0] }];
    open(PAGE, viewer);
    await toCell();
    await marked();
    expect(within(await locksCard()).queryByRole("button")).not.toBeInTheDocument();
    expect(locking()).toEqual([]);
    press("l");
    press("u");
    expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
  });

  it("a version that is no longer a draft only shows its locks", async () => {
    add();
    marks = [{ code: "BEB", locked: [12, 0], partly: [0, 0] }];
    open();
    await toCell();
    await marked();
    press("u");
    await dialog();
    made = { ...plan, status: "in_review" };
    send("Mudou", ptBR["planning.unlock.do"]);
    expect(await form().findByRole("alert")).toHaveTextContent(ptBR["planning.edit.notDraft"]);
    fireEvent.click(
      form().getAllByRole("button", { name: ptBR["common.close"] })[0] as HTMLElement,
    );
    await closed();
    await waitFor(() => {
      expect(locking()).toEqual([]);
    });
    expect(barSays()).toHaveTextContent(/: travada$/);
  });
});

describe("unlocking", () => {
  it("unlocks what another person locked, from the list, which keeps the focus", async () => {
    add();
    add({ first: "2027-01-11", last: "2027-01-11", reason: "Outra" });
    marks = [{ code: "BEB", locked: [12, 12], partly: [0, 0] }];
    open();
    const card = await locksCard();
    expect(within(card).getAllByText(/outra pessoa/)).toHaveLength(2);
    const button = within(card).getByRole("button", { name: "Destravar a trava 1" });
    button.focus();
    fireEvent.click(button);
    await dialog();
    send("Mudou", ptBR["planning.unlock.do"]);
    await closed();
    expect(sent[0]?.path).toBe(`/locks/${edits[0]?.id ?? ""}:unlock`);
    await waitFor(() => {
      expect(within(card).getAllByRole("button")).toHaveLength(1);
    });
    await waitFor(() => {
      expect(card).toHaveFocus();
    });
  });

  /** Two locks that hold the cell and one that does not. */
  const three = () => {
    const wide = add({ last: "2027-01-11", reason: "Largo" });
    const other = add({ scope: [{ ...BEB, codes: ["LIM"] }], reason: "Outro" });
    const all = add({ scope: [], reason: "Tudo" });
    marks = [{ code: "BEB", locked: [12, 12], partly: [0, 0] }];
    holds = () => inForce().filter(({ id }) => id !== other.id);
    return { wide, other, all };
  };
  const names = (card: HTMLElement) =>
    within(card)
      .queryAllByRole("listitem")
      .map((one) => /Largo|Outro|Tudo/.exec(one.textContent)?.[0]);
  const status = (card: HTMLElement) => within(card).getByRole("status");
  const button = (card: HTMLElement, name: string) => within(card).getByRole("button", { name });

  it("a cell that other locks hold shows those alone, and all of them again on request", async () => {
    three();
    open();
    await toCell();
    await marked();
    press("u");
    const card = await locksCard();
    expect(card).toHaveFocus();
    await waitFor(() => {
      expect(names(card)).toEqual(["Tudo", "Largo"]);
    });
    expect(status(card)).toHaveTextContent(
      /^Bebidas, 04\/01\/2027: a célula está presa por estas 2 travas/,
    );
    expect(cells).toEqual([{ scope: [BEB], first: "2027-01-04", last: "2027-01-04" }]);
    expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
    expect(await axeViolations()).toEqual([]);

    fireEvent.click(button(card, ptBR["planning.locks.all"]));
    expect(names(card)).toEqual(["Tudo", "Outro", "Largo"]);
    expect(status(card)).toBeEmptyDOMElement();
    expect(card).toHaveFocus();
  });

  it("a late answer never shows the locks of another cell", async () => {
    const { wide, all } = three();
    let first: () => void = () => {};
    const answers = [
      new Promise<Edit[]>((resolve) => {
        first = () => {
          resolve([wide]);
        };
      }),
      Promise.resolve([all]),
    ];
    holds = () => answers.shift() ?? [];
    open();
    await toCell();
    await marked();
    press("u");
    const card = await locksCard();
    expect(status(card)).toHaveTextContent(/^Bebidas, 04\/01\/2027: procurando/);
    expect(names(card)).toEqual([]);
    act(() => {
      grid().focus();
    });
    press("End"); // the next period
    press("u");
    await waitFor(() => {
      expect(names(card)).toEqual(["Tudo"]);
    });
    await act(async () => {
      first();
      await new Promise((resolve) => setTimeout(resolve, 50));
    });
    expect(names(card)).toEqual(["Tudo"]);
    expect(cells).toHaveLength(2);
  });

  it("shows every lock when those of the cell could not be read, and asks again", async () => {
    three();
    open();
    await toCell();
    await marked();
    refusals = { query: [{ code: "unexpected" }] };
    press("u");
    const card = await locksCard();
    const again = await within(card).findByRole("button", { name: ptBR["common.retry"] });
    expect(names(card)).toEqual(["Tudo", "Outro", "Largo"]);
    expect(status(card)).toHaveTextContent(/não foi possível ler as travas da célula/);
    again.focus();
    fireEvent.click(again);
    await waitFor(() => {
      expect(names(card)).toEqual(["Tudo", "Largo"]);
    });
    expect(card).toHaveFocus();
  });

  it("a lock that was taken away leaves, and the last one leaves the words and the focus", async () => {
    const { wide, other, all } = three();
    add({ operation: "unlock", undoes: other.seq });
    open();
    await toCell();
    await marked();
    press("u");
    const card = await locksCard();
    for (const [lock, left] of [
      [all, ["Largo"]],
      [wide, []],
    ] as const) {
      const name = ptBR["planning.unlock.one"].replace("{seq}", String(lock.seq));
      fireEvent.click(await within(card).findByRole("button", { name }));
      await dialog();
      send("Mudou", ptBR["planning.unlock.do"]);
      await closed();
      await waitFor(() => {
        expect(names(card)).toEqual(left);
      });
    }
    await waitFor(() => {
      expect(status(card)).toHaveTextContent(/nenhuma trava prende a célula agora/);
    });
    expect(card).toHaveFocus();
    fireEvent.click(button(card, ptBR["common.close"]));
    expect(card).not.toBeInTheDocument();
    expect(grid()).toHaveFocus();
  });

  it("a lock that is made meanwhile has the cell asked about again", async () => {
    three();
    open();
    await toCell();
    await marked();
    press("u");
    const card = await locksCard();
    await waitFor(() => {
      expect(names(card)).toEqual(["Tudo", "Largo"]);
    });
    act(() => {
      grid().focus();
    });
    press("l");
    await dialog();
    send("Outro acordo");
    await closed();
    await waitFor(() => {
      expect(names(card)).toEqual(["Outro", "Tudo", "Largo"]);
    });
    expect(cells.length).toBeGreaterThan(1);
    expect(new Set(cells.map((one) => JSON.stringify(one))).size).toBe(1);
  });

  it("waits for a plan that is being prepared, and keeps the list after a failure", async () => {
    three();
    open();
    await toCell();
    await marked();
    refusals = { query: [{ code: "unexpected" }, { code: "grid_not_ready" }] };
    press("u");
    const card = await locksCard();
    fireEvent.click(await within(card).findByRole("button", { name: ptBR["common.retry"] }));
    await waitFor(() => {
      expect(status(card)).toHaveTextContent(/procurando as travas/);
    });
    expect(names(card)).toEqual(["Tudo", "Outro", "Largo"]);
    await waitFor(
      () => {
        expect(names(card)).toEqual(["Tudo", "Largo"]);
      },
      { timeout: 4500 },
    );
  });

  it("says when no lock holds the cell any more, and keeps the others at hand", async () => {
    three();
    holds = () => [];
    open();
    await toCell();
    await marked();
    press("u");
    const card = await locksCard();
    await waitFor(() => {
      expect(status(card)).toHaveTextContent(/nenhuma trava prende a célula agora/);
    });
    fireEvent.click(button(card, ptBR["planning.locks.all"]));
    expect(names(card)).toHaveLength(3);
  });

  it("another view of the grid goes back to all the locks", async () => {
    three();
    open();
    await toCell();
    await marked();
    press("u");
    const card = await locksCard();
    await waitFor(() => {
      expect(names(card)).toHaveLength(2);
    });
    fireEvent.change(screen.getByRole("combobox", { name: ptBR["planning.view.bucket"] }), {
      target: { value: "month" },
    });
    await waitFor(() => {
      expect(names(card)).toHaveLength(3);
    });
    expect(status(card)).toBeEmptyDOMElement();
  });

  it("never says that a cell is free while a lock is being applied", async () => {
    add({ scope: [], status: "pending" });
    open();
    await toCell();
    await marked(/está sendo aplicada/);
    const card = await locksCard();
    press("u");
    expect(card).toHaveFocus();
    await waitFor(() => {
      expect(status(card)).toHaveTextContent(/a célula está presa por esta trava/);
    });
    expect(screen.queryByText(/não há trava para tirar/)).not.toBeInTheDocument();
  });

  it("says that a cell has no lock", async () => {
    open();
    await toCell();
    await marked(/sem trava/);
    press("u");
    expect(
      await screen.findByText("Bebidas, 04/01/2027: não há trava para tirar."),
    ).toBeInTheDocument();
  });

  it("says that a lock is gone, and that one is still being applied", async () => {
    const lock = add({ status: "pending" });
    open();
    await toCell();
    await marked(/está sendo aplicada/);
    expect(barSays()).not.toHaveTextContent(ptBR["planning.lock.none"]);
    lock.status = "applied";
    marks = [{ code: "BEB", locked: [12, 0], partly: [0, 0] }];
    await waitFor(
      () => {
        expect(barSays()).toHaveTextContent(/: travada$/);
      },
      { timeout: 4000 },
    );
    press("u");
    await dialog();
    add({ operation: "unlock", undoes: 1 });
    send("Mudou", ptBR["planning.unlock.do"]);
    expect(await form().findByRole("alert")).toHaveTextContent(ptBR["planning.unlock.gone"]);
    fireEvent.click(
      form().getAllByRole("button", { name: ptBR["common.close"] })[0] as HTMLElement,
    );
    await closed();
    await marked(/: sem trava$/);
    expect(
      screen.queryByRole("region", { name: ptBR["planning.locks.title"] }),
    ).not.toBeInTheDocument();
  });
});

describe("an edit around locks", () => {
  const confirm = ptBR["planning.edit.confirm"];
  const factOf = (id: keyof typeof ptBR) => form().getByText(ptBR[id]).nextElementSibling;
  async function type(text: string) {
    await toCell();
    press("F2");
    const field = await screen.findByRole("textbox");
    fireEvent.change(field, { target: { value: text } });
    fireEvent.keyDown(field, { key: "Enter" });
    await dialog();
  }

  it("says what the locked cells hold, and what the others get", async () => {
    open();
    await type("1750");
    await form().findByText(ptBR["planning.lock.carry"]);
    expect(factOf("planning.lock.held")).toHaveTextContent("1.250");
    expect(factOf("planning.lock.others")).toHaveTextContent("de 250 para 500");
    expect(factOf("planning.lock.series")).toHaveTextContent("4");
    expect(factOf("planning.lock.seriesPartly")).toHaveTextContent("1");
    expect(await axeViolations()).toEqual([]);
  });

  it("says nothing of locks when none meets the edit", async () => {
    says = { locked: 0, series_locked: 0, series_partly_locked: 0 };
    open();
    await type("1750");
    await form().findByText(ptBR["planning.edit.before"]);
    expect(form().queryByText(ptBR["planning.lock.held"])).not.toBeInTheDocument();
    expect(form().queryByText(ptBR["planning.lock.carry"])).not.toBeInTheDocument();
  });

  it("has to be ticked when only the locked cells keep a number", async () => {
    says = { series_to_zero: 8 };
    open();
    await type("1250");
    await form().findByText(/^8 séries que não estão travadas vão ficar em zero/);
    expect(form().queryByText(/não venderam nada/)).not.toBeInTheDocument();
    send("Contrato", confirm);
    expect(form().getByText(ptBR["planning.warning.missing"])).toBeInTheDocument();
  });

  it("says the lowest total possible, in the check and on confirming", async () => {
    const refusal = { code: "locks_exceed_total", locked: 1250.451 };
    refusals.preview = [refusal];
    open();
    await type("1000");
    const words = "As células travadas têm 1.250,46. Esse é o menor total possível.";
    expect(await form().findByRole("alert")).toHaveTextContent(words);
    fireEvent.click(form().getByRole("button", { name: ptBR["common.retry"] }));
    await form().findByText(ptBR["planning.edit.before"]);
    await waitFor(() => {
      expect(form().getByRole("button", { name: confirm })).toHaveAttribute(
        "aria-disabled",
        "false",
      );
    });
    // The list of edits is read at the same path: only what is sent is refused.
    const { api: before } = provider;
    provider.api = (request) =>
      request.method === "POST" && request.url.endsWith("/adjustments")
        ? Promise.resolve(Response.json(refusal, { status: 409 }))
        : before(request);
    send("Promoção", confirm);
    expect(await form().findByRole("alert")).toHaveTextContent(words);
    expect(form().getByRole("textbox")).toHaveValue("Promoção");
  });

  it("says that every cell is locked", async () => {
    refusals.preview = [{ code: "scope_locked" }];
    open();
    await type("1000");
    expect(await form().findByRole("alert")).toHaveTextContent(ptBR["planning.error.scope_locked"]);
  });

  it("waits for an unlock, asks again by itself and keeps the reason", async () => {
    add();
    const unlock = add({ operation: "unlock", undoes: 1, status: "pending" });
    refusals.preview = [{ code: "adjustments_pending" }];
    open();
    await type("1750");
    await form().findByText(ptBR["planning.lock.unlocking"]);
    expect(form().queryByRole("alert")).not.toBeInTheDocument();
    fireEvent.change(form().getByRole("textbox"), { target: { value: "Promoção" } });
    unlock.status = "applied";
    await form().findByText(ptBR["planning.edit.before"], {}, { timeout: 4000 });
    expect(form().queryByText(ptBR["planning.lock.unlocking"])).not.toBeInTheDocument();
    expect(form().getByRole("textbox")).toHaveValue("Promoção");
  });

  it("says after a while that a large edit takes minutes", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    try {
      add({ operation: "set_total", rule: "equal", status: "pending" });
      open();
      await said("planning.edits.isPending");
      const long = new RegExp(ptBR["planning.edits.isLong"]);
      expect(screen.queryByText(long)).not.toBeInTheDocument();
      await act(() => vi.advanceTimersByTimeAsync(LONG_MS + 1000));
      expect(screen.getByText(long)).toBeInTheDocument();
      expect(within(grid()).getByText("1.500")).toBeInTheDocument();
    } finally {
      vi.useRealTimers();
    }
  });
});
