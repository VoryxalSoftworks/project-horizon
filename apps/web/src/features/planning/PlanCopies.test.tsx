/** Making a version from an earlier one inside the app, against an API that copies its edits, applies them when told to,
 * and reports on them as the backend does (`planning/http/edits.py`). */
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
import type { CarriedEdit, Edit } from "./edits";
import { answer, plan as earlier, planApi, PLAN_ID, type GridQuery } from "./fixtures";
import type { Run } from "./lifecycle";
import { refusalMessage } from "./messages";
import { REPORT_MS } from "./useCarried";
import { FOLLOW_MS } from "./useEdits";

const COPY_ID = "01a2a8bc-0000-7000-8000-0000000000ff";
const NEWER_ID = "01a2a8bc-0000-7000-8000-000000000003";
const NEWEST_ID = "01a2a8bc-0000-7000-8000-000000000004";
const PAGE = 50;
const planner = meFixture({ permissions: ["data.read", "consensus.edit"] });
const reader = meFixture({ permissions: ["data.read", "plans.publish"] });

const run: Run = {
  id: earlier.run_id,
  scope: "default",
  status: "completed",
  snapshot_id: "01a2a8bc-0000-7000-8000-0000000000aa",
  inventory_snapshot_id: null,
  as_of: "2027-01-04",
  horizon: 52,
  configuration_sha256: "0".repeat(64),
  compared_run_id: null,
  pins: [],
  created_at: "2026-12-23T10:00:00Z",
  finished_at: "2026-12-23T11:00:00Z",
  error_code: null,
  published_at: "2026-12-23T11:00:00Z",
};
const newer: Run = { ...run, id: NEWER_ID, as_of: "2027-02-01", horizon: 48 };
const copy: Plan = {
  ...earlier,
  id: COPY_ID,
  version: 4,
  name: "Janeiro, segunda rodada",
  run_id: NEWER_ID,
  based_on: PLAN_ID,
};

let provider: FakeProvider;
let session: Session;
let plans: Map<string, Plan>;
let runs: Run[];
/** The edits of the copy, the oldest first, with what each added in the earlier version. */
let edits: CarriedEdit[];
let copies: { from: string; key: string | null; body: { name: string; run_id?: string } }[];
/** How often each path was read or asked. */
let asked: Record<string, number>;
/** The codes of the next refusals, by the end of the path; "lost": it is done, and its answer is lost. */
let refusals: Record<string, string[] | undefined>;
/** Whether the edits are of the numbers that a new one changes. */
let overlaps: boolean;

function carry(count: number, change: Partial<CarriedEdit> = {}) {
  for (let left = count; left > 0; left -= 1) {
    const seq = edits.length + 1;
    edits.push({
      id: `01a2a8bc-0000-7000-8000-000000001${String(seq).padStart(3, "0")}`,
      seq,
      base_seq: seq - 1,
      operation: "set_total",
      value: 1000,
      undoes: null,
      carried_from: seq,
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
      delta_before: 100,
      ...change,
    });
  }
}
const waiting = { status: "pending", series: null, delta: null } as const;
const failed = (error_code: string) =>
  ({ status: "failed", series: null, delta: null, error_code }) as const;
const apply = (some = edits) => {
  for (const edit of some) Object.assign(edit, { status: "applied", series: 10, delta: 100 });
};
const applied = () => {
  const first = edits.find(({ status }) => status === "pending");
  return first === undefined ? edits.length : first.seq - 1;
};

const refuse = (code: string, status = 409) => Response.json({ code }, { status });
const page = (items: Edit[], cursor: string | null) => {
  const start = Number(cursor ?? 0);
  const next = start + PAGE < items.length ? String(start + PAGE) : null;
  return Response.json({ items: items.slice(start, start + PAGE), next_cursor: next });
};

async function api(request: Request, me: Me): Promise<Response> {
  const { pathname, searchParams } = new URL(request.url);
  const name = pathname.split(/[/:]/).at(-1) ?? "";
  asked[name] = (asked[name] ?? 0) + 1;
  const refusal = refusals[name]?.shift();
  if (refusal === "unreachable") throw new TypeError("no network");
  if (refusal !== undefined && refusal !== "lost") return refuse(refusal);
  if (pathname === "/api/v1/forecast-runs")
    return Response.json({ items: runs, next_cursor: null });
  const one = runs.find(({ id }) => pathname === `/api/v1/forecast-runs/${id}`);
  if (one !== undefined) return Response.json(one);
  const [, id = "", rest = ""] = /^\/api\/v1\/plan-versions\/([^/:]+)(.*)$/.exec(pathname) ?? [];
  const plan = plans.get(id);
  if (rest === ":copy") {
    const body = (await request.clone().json()) as { name: string; run_id?: string };
    copies.push({ from: id, key: request.headers.get("Idempotency-Key"), body });
    if (body.run_id !== undefined && body.run_id !== runs[0]?.id)
      return refuse("run_not_published");
    const made = { ...copy, name: body.name, run_id: body.run_id ?? earlier.run_id };
    plans.set(COPY_ID, made);
    if (refusal === "lost") throw new TypeError("the answer was lost");
    return Response.json(made, { status: 201 });
  }
  const own = id === COPY_ID ? edits : [];
  if (rest === "/adjustments:preview")
    return Response.json({
      seq: applied(),
      before: 1500.4,
      after: 2000,
      statistical: 1500.4,
      basis: "consensus",
      series: 10,
      series_changed: 10,
      series_at_zero: 0,
      series_from_zero: 0,
      series_to_zero: 0,
      others: overlaps ? own : [],
    });
  if (rest === "/adjustments" && request.method === "POST") {
    carry(1, { ...waiting, carried_from: null, created_by: me.user_id });
    return Response.json({ ...edits.at(-1), unseen: [] }, { status: 202 });
  }
  if (rest === "/adjustments") return page([...own].reverse(), searchParams.get("cursor"));
  if (rest === "/carried-adjustments") {
    if (own.some(({ status, carried_from: from }) => status === "pending" && from !== null))
      return refuse("adjustments_pending");
    const report = own.filter(
      ({ status, delta, delta_before: before }) =>
        status === "failed" || Math.abs((delta ?? 0) - before) > 0.1 * Math.abs(before),
    );
    return page(report, searchParams.get("cursor"));
  }
  if (rest === "/grid:query") {
    const seq = id === COPY_ID ? applied() : 0;
    const found = answer((await request.clone().json()) as GridQuery);
    return Response.json({ ...found, seq, pending: seq < own.length });
  }
  if (rest === "" && plan !== undefined) return Response.json(plan, { headers: { ETag: '"1"' } });
  if (rest === "/locks") return page([], null);
  if (rest === "/demand-review") return refuse("demand_review_not_found", 404);
  if (rest === "/grid:comments") return Response.json({ periods: [], rows: [] });
  if (id !== "") return refuse("plan_version_not_found", 404);
  return planApi(pathname) ?? apiFor(me)(request);
}

function open(id = PLAN_ID, me = planner) {
  provider.api = (request) => api(request, me);
  return openApp(`/plans/${id}`, session);
}

const button = (name: string) => screen.findByRole("button", { name });
const form = () => screen.findByRole("form", { name: ptBR["planning.copy.title"] });
const openForm = async () => {
  fireEvent.click(await button(ptBR["planning.copy.title"]));
  return within(await form());
};
const send = (name: string) => {
  fireEvent.change(screen.getByLabelText(ptBR["planning.plans.name"]), { target: { value: name } });
  fireEvent.click(screen.getByRole("button", { name: ptBR["planning.copy.create"] }));
};
/** A new total in the first number of the grid. */
async function typeTotal() {
  const grid = await screen.findByRole("treegrid");
  act(() => {
    grid.focus();
  });
  for (const key of ["End", "ArrowLeft", "F2"]) fireEvent.keyDown(grid, { key });
  const field = await screen.findByRole("textbox");
  fireEvent.change(field, { target: { value: "2000" } });
  fireEvent.keyDown(field, { key: "Enter" });
}
const said = (id: keyof typeof ptBR) => screen.findByText(ptBR[id]);
const madeFrom = () => screen.findByText(/^Feita a partir de.*previsão\.$/);
const report = () => screen.findByRole("region", { name: ptBR["planning.carried.title"] });
/** The cells of the report, by row. */
const cells = async () =>
  within(await report())
    .getAllByRole("row")
    .slice(1)
    .map((row) =>
      [...row.children].map((cell) => cell.textContent.replaceAll("\u00a0", " ").trim()),
    );

beforeEach(() => {
  localStorage.setItem(LOCALE_STORAGE_KEY, "pt-BR");
  provider = fakeProvider();
  session = new Session();
  plans = new Map([[PLAN_ID, earlier]]);
  runs = [newer, run];
  edits = [];
  copies = [];
  asked = {};
  refusals = {};
  overlaps = true;
  // jsdom has no layout: without a size, nothing is on screen.
  vi.spyOn(Element.prototype, "clientHeight", "get").mockReturnValue(600);
  vi.spyOn(Element.prototype, "clientWidth", "get").mockReturnValue(1200);
});

afterEach(() => {
  cleanup();
  session.close();
  localStorage.clear();
  vi.useRealTimers();
  vi.restoreAllMocks();
});

describe("making a version from another", () => {
  it.each(["draft", "in_review", "published", "superseded", "frozen"])(
    "makes a version from one in any state: %s",
    async (status) => {
      plans.set(PLAN_ID, { ...earlier, status });
      const router = open();
      await openForm();
      send("  Janeiro, segunda rodada ");
      await screen.findByRole("heading", { name: copy.name });
      expect(router.state.location.pathname).toBe(`/plans/${COPY_ID}`);
      expect(copies).toMatchObject([
        { from: PLAN_ID, body: { name: copy.name, run_id: NEWER_ID } },
      ]);
    },
  );

  it("offers the published forecast and the same one", async () => {
    open();
    const shown = await openForm();
    const published = shown.getByRole("radio", { name: ptBR["planning.copy.newer"] });
    const same = shown.getByRole("radio", { name: ptBR["planning.copy.same"] });
    expect(published).toBeChecked();
    expect(published).toHaveAccessibleDescription(/01\/02\/2027.*48 períodos.*totais/);
    expect(same).toHaveAccessibleDescription(/04\/01\/2027.*52 períodos.*mesmos/);
    expect(await axeViolations()).toEqual([]);

    fireEvent.click(same);
    send("Igual");
    expect(await madeFrom()).toHaveTextContent("na mesma previsão");
    expect(copies[0]?.body).toEqual({ name: "Igual" });
  });

  it("offers no choice on the published forecast", async () => {
    runs = [run];
    open();
    const shown = await openForm();
    expect(shown.getByText(ptBR["planning.copy.only"])).toBeInTheDocument();
    expect(shown.queryByRole("radio")).not.toBeInTheDocument();
    send("Igual");
    await madeFrom();
    expect(copies[0]?.body).toEqual({ name: "Igual" });
  });

  it("stays on the same forecast when the published one cannot be read", async () => {
    refusals["forecast-runs"] = ["unreachable"];
    open();
    const shown = await openForm();
    expect(shown.getByText(ptBR["planning.copy.unknown"])).toBeInTheDocument();
    send("Igual");
    await madeFrom();
    expect(copies[0]?.body).toEqual({ name: "Igual" });
  });

  it("shows the newer forecast when one was published meanwhile, and keeps the name", async () => {
    open();
    await openForm();
    runs = [{ ...newer, id: NEWEST_ID, as_of: "2027-03-01" }, newer, run];
    send("Março");
    await said("planning.error.run_not_published");
    const again = within(await form());
    expect(again.getByRole("radio", { checked: true })).toHaveAccessibleDescription(/01\/03\/2027/);
    expect(again.getByLabelText(ptBR["planning.plans.name"])).toHaveValue("Março");
    fireEvent.click(again.getByRole("button", { name: ptBR["planning.copy.create"] }));
    await madeFrom();
    expect(copies.map(({ body }) => body.run_id)).toEqual([NEWER_ID, NEWEST_ID]);
    expect(new Set(copies.map(({ key }) => key)).size).toBe(2);
  });

  it("repeats a lost request with the same key", async () => {
    refusals.copy = ["lost"];
    open();
    await openForm();
    send("Fevereiro");
    await said("planning.error.unreachable");
    fireEvent.click(await button(ptBR["planning.copy.create"]));
    await madeFrom();
    expect(copies).toHaveLength(2);
    expect(copies[0]?.key).toBeTruthy();
    expect(copies[1]).toEqual(copies[0]);
  });

  it("asks for a name, and says when this version still has edits to apply", async () => {
    refusals.copy = ["adjustments_pending"];
    open();
    await openForm();
    send(" ");
    expect(screen.getByText(ptBR["planning.copy.nameMissing"])).toBeInTheDocument();
    expect(asked.copy).toBeUndefined();
    await waitFor(() => {
      expect(screen.getByRole("button", { name: ptBR["planning.copy.create"] })).toHaveAttribute(
        "aria-disabled",
        "false",
      );
    });
    send("Fevereiro");
    await said("planning.error.adjustments_pending");
    fireEvent.click(await button(ptBR["planning.copy.create"]));
    await madeFrom();
  });

  it("cannot be closed while it is sent", async () => {
    let answered: (() => void) | undefined;
    open();
    const next = provider.api;
    provider.api = async (request) => {
      if (request.url.endsWith(":copy"))
        await new Promise<void>((resolve) => {
          answered = resolve;
        });
      return next(request);
    };
    const shown = await openForm();
    send("Fevereiro");
    await waitFor(() => {
      expect(answered).toBeDefined();
    });
    expect(shown.getByRole("button", { name: ptBR["common.close"] })).toBeDisabled();
    expect(await button(ptBR["planning.copy.title"])).toBeDisabled();
    answered?.();
    await madeFrom();
  });

  it("is not offered to who may not edit", async () => {
    plans.set(PLAN_ID, { ...earlier, status: "in_review" });
    open(PLAN_ID, reader);
    await button(ptBR["planning.move.publish"]);
    expect(
      screen.queryByRole("button", { name: ptBR["planning.copy.title"] }),
    ).not.toBeInTheDocument();
  });
});

describe("where a version came from", () => {
  beforeEach(() => {
    plans.set(COPY_ID, copy);
  });

  it("says which version it was made from", async () => {
    open(COPY_ID);
    const line = await madeFrom();
    expect(line).toHaveTextContent("Feita a partir de Janeiro (versão 3), em outra previsão.");
    expect(within(line).getByRole("link")).toHaveAttribute("href", `/plans/${PLAN_ID}`);
  });

  it("keeps the link when the earlier version cannot be read", async () => {
    plans.delete(PLAN_ID);
    open(COPY_ID);
    expect(await screen.findByRole("link", { name: "outra versão" })).toBeInTheDocument();
  });

  it("says nothing of it for a version that was made from no other", async () => {
    open();
    await screen.findByRole("treegrid");
    expect(screen.queryByText(/Feita a partir/)).not.toBeInTheDocument();
    expect(asked["carried-adjustments"]).toBeUndefined();
  });
});

describe("while the edits are being applied", () => {
  beforeEach(() => {
    plans.set(COPY_ID, copy);
    vi.useFakeTimers({ shouldAdvanceTime: true });
  });
  const pass = (ms: number) => act(() => vi.advanceTimersByTimeAsync(ms));

  it("says that the edits are being applied until they are", async () => {
    carry(2, waiting);
    open(COPY_ID);
    const status = await said("planning.carried.waiting");
    expect(status).toHaveAttribute("role", "status");
    expect(screen.queryByText(ptBR["planning.edits.isPending"])).not.toBeInTheDocument();
    expect(screen.queryByText(ptBR["planning.carried.title"])).not.toBeInTheDocument();
    expect(await axeViolations()).toEqual([]);
    refusals["carried-adjustments"] = ["unreachable"]; // one that passes
    await pass(REPORT_MS);
    expect(status).toHaveTextContent(ptBR["planning.carried.waiting"]);
    apply();
    await pass(REPORT_MS);
    await waitFor(() => {
      expect(status).toHaveTextContent(ptBR["planning.carried.done"]);
    });
  });

  it("reads the numbers once when many edits end", async () => {
    carry(120, waiting);
    open(COPY_ID);
    await screen.findByRole("treegrid");
    await said("planning.carried.waiting");
    asked = {};
    // Those of the first page of the list are the last to be applied.
    for (let done = 0; done < 120; done += 10) {
      apply(edits.slice(done, done + 10));
      if (done < 110) await pass(REPORT_MS);
    }
    expect(asked.query).toBeUndefined();
    expect(asked.adjustments).toBeUndefined();
    await pass(10_000);
    await said("planning.carried.done");
    await pass(10_000);
    expect(asked.query).toBe(1);
    expect(asked.adjustments).toBeLessThanOrEqual(2);
  });

  it("goes on saying so when the report cannot be read", async () => {
    carry(120, waiting);
    refusals["carried-adjustments"] = ["forbidden"];
    open(COPY_ID);
    await screen.findByRole("treegrid");
    const card = within(await report());
    expect(card.getByRole("alert")).toHaveTextContent(ptBR["planning.error.forbidden"]);
    await said("planning.carried.waiting");
    asked = {};
    apply(edits.slice(0, 100));
    await pass(20_000);
    expect(asked).toEqual({}); // the grid is not read for each edit
    apply();
    fireEvent.click(card.getByRole("button", { name: ptBR["common.retry"] }));
    const done = await said("planning.carried.done");
    expect(done).toHaveFocus();
  });

  it("tries again by itself when the first answer does not come", async () => {
    carry(1, waiting);
    refusals["carried-adjustments"] = ["unreachable"];
    open(COPY_ID);
    await said("planning.carried.waiting");
    apply();
    await pass(REPORT_MS);
    await said("planning.carried.done");
    expect(screen.queryByRole("alert")).not.toBeInTheDocument();
  });

  it("says at once what does not pass, also while edits wait", async () => {
    carry(1, waiting);
    refusals["carried-adjustments"] = ["adjustments_pending", "forbidden"];
    open(COPY_ID);
    await said("planning.carried.waiting");
    await pass(REPORT_MS);
    expect(within(await report()).getByRole("alert")).toHaveTextContent(
      ptBR["planning.error.forbidden"],
    );
  });

  it("asks nothing while the page is hidden", async () => {
    carry(1, waiting);
    open(COPY_ID);
    await said("planning.carried.waiting");
    const hidden = vi.spyOn(document, "hidden", "get").mockReturnValue(true);
    asked = {};
    await pass(20_000);
    expect(asked["carried-adjustments"]).toBeUndefined();
    hidden.mockReturnValue(false);
    apply();
    await pass(REPORT_MS);
    await said("planning.carried.done");
  });

  it("lets nobody confirm a total over them", async () => {
    carry(1, waiting);
    open(COPY_ID);
    await said("planning.carried.waiting");
    await typeTotal();
    await said("planning.edit.waiting");
    const confirm = () => button(ptBR["planning.edit.confirmOver"]);
    expect(await confirm()).toHaveAttribute("aria-disabled", "true");
    apply();
    await pass(REPORT_MS);
    await waitFor(async () => {
      expect(await confirm()).toHaveAttribute("aria-disabled", "false");
    });
  });

  it("says that an edit made meanwhile comes after those of the earlier version", async () => {
    carry(1, waiting);
    overlaps = false;
    open(COPY_ID);
    await said("planning.carried.waiting");
    await typeTotal();
    await said("planning.edit.before");
    const dialog = within(screen.getByRole("dialog"));
    fireEvent.change(dialog.getByRole("textbox"), { target: { value: "Campanha" } });
    fireEvent.click(dialog.getByRole("button", { name: ptBR["planning.edit.confirm"] }));
    await said("planning.carried.queued");
    apply();
    await pass(10_000);
    await said("planning.edits.isApplied");
    expect(screen.queryByText(ptBR["planning.carried.queued"])).not.toBeInTheDocument();
  });

  it("asks less often, and stops after five minutes", async () => {
    carry(1, waiting);
    open(COPY_ID);
    await said("planning.carried.waiting");
    await pass(FOLLOW_MS + 20_000);
    await said("planning.carried.slow");
    expect(asked["carried-adjustments"]).toBeLessThanOrEqual(39);
    asked = {};
    await pass(60_000);
    expect(asked["carried-adjustments"]).toBeUndefined();
    apply();
    fireEvent.click(await button(ptBR["planning.edits.look"]));
    expect(await said("planning.carried.done")).toHaveFocus();
  });

  it("asks nothing once the person left the page", async () => {
    carry(1, waiting);
    const router = open(COPY_ID);
    await said("planning.carried.waiting");
    await act(() => router.navigate({ to: "/plans" }));
    asked = {};
    await pass(60_000);
    expect(asked["carried-adjustments"]).toBeUndefined();
  });
});

describe("the edits to look at again", () => {
  beforeEach(() => {
    plans.set(COPY_ID, copy);
  });

  it("lists what each edit added before and adds now, with the reason", async () => {
    carry(1);
    carry(1, { delta: 900, delta_before: 3500 });
    carry(1, { ...failed("periods_gone"), operation: "delta", value: 500, delta_before: 500 });
    carry(1, { delta: 5, delta_before: -40, operation: "scale", value: 0.5 });
    carry(1, { operation: "undo", undoes: 4, delta: -5, delta_before: -5, carried_from: null });
    open(COPY_ID);
    expect(await cells()).toEqual([
      [
        "2",
        "Total de 1.000Produto: Categoria BEB; 04/01/2027" + ptBR["planning.how.proportional"],
        "+3.500",
        "+900",
        ptBR["planning.carried.changed"],
      ],
      [
        "3",
        "+500 no totalProduto: Categoria BEB; 04/01/2027" + ptBR["planning.how.proportional"],
        "+500",
        "Nada",
        ptBR["planning.carried.failed"] + ptBR["planning.carried.periodsGone"],
      ],
      [
        "4",
        "Multiplicado por 0,5Produto: Categoria BEB; 04/01/2027" +
          ptBR["planning.how.proportional"],
        "-40",
        "+5",
        ptBR["planning.edits.undone"],
      ],
    ]);
    fireEvent.click(await button(ptBR["planning.carried.show"]));
    expect(await report()).toHaveFocus();
    expect(await axeViolations()).toEqual([]);
  });

  it.each([
    ["nothing_to_spread", "planning.carried.nothingToSpread"],
    ["invalid_adjustment", "planning.error.invalid_adjustment"],
    ["periods_gone", "planning.carried.periodsGone"],
    ["demand_type_required", "planning.carried.demandTypeRequired"],
    ["not_applied", "planning.edits.notApplied"],
  ])("has words for every reason of the contract: %s", (code, id) => {
    expect(refusalMessage({ error_code: code, carried_from: 1 })).toBe(id);
  });

  it("has words for an edit by sales that had nothing to go by", () => {
    const refused = { error_code: "nothing_to_spread", rule: "reference" } as const;
    expect(refusalMessage({ ...refused, carried_from: 1 })).toBe("planning.carried.nothingSold");
    expect(refusalMessage({ ...refused, carried_from: null })).toBe("planning.edits.nothingSold");
  });

  it("says that there is nothing to look at", async () => {
    carry(3);
    open(COPY_ID, reader);
    expect(within(await report()).getByText(ptBR["planning.carried.none"])).toBeInTheDocument();
    expect(screen.queryByText(ptBR["planning.carried.done"])).not.toBeInTheDocument(); // long ago
  });

  it("reads the report a page at a time", async () => {
    carry(PAGE + 5, failed("periods_gone"));
    open(COPY_ID);
    expect(await cells()).toHaveLength(PAGE);
    fireEvent.click(within(await report()).getByRole("button", { name: ptBR["common.more"] }));
    await waitFor(async () => {
      expect(await cells()).toHaveLength(PAGE + 5);
    });
  });

  it("says why the report cannot be read, and reads it again", async () => {
    refusals["carried-adjustments"] = ["forbidden"];
    open(COPY_ID);
    const card = within(await report());
    expect(card.getByRole("alert")).toHaveTextContent(ptBR["planning.error.forbidden"]);
    fireEvent.click(card.getByRole("button", { name: ptBR["common.retry"] }));
    await said("planning.carried.none");
    expect(await said("planning.carried.done")).toHaveFocus();
  });
});

describe("by keyboard", () => {
  it("makes a version by keyboard, and puts the focus on the new one", async () => {
    open();
    const opener = await button(ptBR["planning.copy.title"]);
    opener.focus();
    expect(opener.tagName).toBe("BUTTON"); // Enter and Space press it
    fireEvent.click(opener);
    const shown = await form();
    await waitFor(() => {
      expect(shown).toHaveFocus();
    });
    const fields = within(shown);
    const name = fields.getByLabelText(ptBR["planning.plans.name"]);
    // The browser moves between radios of one name with the arrows, and sends a form with Enter.
    expect(fields.getAllByRole<HTMLInputElement>("radio").map((one) => one.name)).toEqual([
      "forecast",
      "forecast",
    ]);
    name.focus();
    fireEvent.change(name, { target: { value: "Fevereiro" } });
    fireEvent.submit(shown);
    const line = await madeFrom();
    await waitFor(() => {
      expect(line).toHaveFocus();
    });
  });

  it("gives the focus back when it is closed", async () => {
    open();
    const shown = await openForm();
    fireEvent.click(shown.getByRole("button", { name: ptBR["common.close"] }));
    expect(await button(ptBR["planning.copy.title"])).toHaveFocus();
    expect(copies).toEqual([]);
  });
});
