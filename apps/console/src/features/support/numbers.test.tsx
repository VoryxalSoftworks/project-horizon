/** The numbers of a forecast and of a plan under a support access: what is asked, when, and what is shown. Synthetic. */
import { fireEvent, screen, waitFor, within } from "@testing-library/react";
import { axeViolations } from "@horizon/web-kit/testing";
import { afterEach, beforeEach, describe, expect, it } from "vitest";

import { ACME, FakeService, openConsole, problem, ptBR } from "../../test/console";
import type {
  SupportAccess,
  SupportCodes,
  SupportPlanNumbers,
  SupportPlanVersion,
  SupportRun,
  SupportSeries,
  SupportSeriesFound,
} from "./api";

const ACCESS = `/console/v1/tenants/${ACME}/support-accesses/a-1`;
const at = (hours: number) => new Date(Date.now() + hours * 3_600_000).toISOString();
const SERIES = "18446744073709551615"; // above what a number of the browser holds
const CODES: SupportCodes = {
  item_code: "SKU-1",
  location_code: "CD-1",
  customer_code: "",
  channel_code: "",
  demand_type: "",
};
const RUN: SupportRun = {
  id: "run-1",
  scope: "default",
  status: "completed",
  error_code: null,
  as_of: "2026-12-07",
  horizon: 2,
  snapshot_id: "snapshot-1",
  inventory_snapshot_id: null,
  code_version: "0.50.0",
  created_at: at(-9),
  finished_at: at(-8),
  published_at: null,
};
const PLAN: SupportPlanVersion = {
  id: "plan-1",
  scope: "default",
  version: 3,
  name: "Plano de janeiro",
  status: "draft",
  revision: 4,
  run_id: "run-1",
  based_on: null,
  created_at: at(-9),
  submitted_at: null,
  review_due_at: null,
  published_at: null,
  freezes_at: null,
  superseded_at: null,
  frozen_at: null,
};
const CHART: SupportSeries = {
  codes: CODES,
  model: "ets",
  bucket: "week",
  history: [
    { period_start: "2026-11-23", quantity: null },
    { period_start: "2026-11-30", quantity: 1234.5 },
  ],
  older_before: "2026-11-23",
  forecast: [
    {
      period_start: "2026-12-07",
      forecast: 77,
      quantiles: [
        { level: 0.1, value: 55 },
        { level: 0.9, value: 99 },
      ],
    },
  ],
};
const ROWS: SupportPlanNumbers = {
  loaded_at: at(-1),
  failure_code: null,
  failed_at: null,
  pending: false,
  periods: ["2026-12-07", "2026-12-14"],
  items: [{ series_id: SERIES, codes: CODES, forecast: [10, 20], plan: [11, 22.25] }],
  next_cursor: null,
};

let service: FakeService;
let access: SupportAccess;
let found: SupportSeriesFound;
let rows: SupportPlanNumbers;
let asked: { path: string; body?: unknown }[]; // the looks at numbers
let refusal: Response | undefined;

const page = (items: unknown[]) => Response.json({ items, next_cursor: null });

async function answer(request: Request): Promise<Response> {
  const { pathname, search } = new URL(request.url);
  const path = pathname.slice(ACCESS.length + 1);
  if (path === "") return Response.json(access);
  if (path === "forecast-runs") return page([RUN]);
  if (path === "forecast-runs/run-1") return Response.json({ ...RUN, configuration: {} });
  if (path === "plan-versions") return page([PLAN]);
  const sent: unknown = request.method === "POST" ? await request.clone().json() : undefined;
  asked.push(sent === undefined ? { path: path + search } : { path: path + search, body: sent });
  if (refusal !== undefined) return refusal.clone();
  if (path.endsWith("series:find")) return Response.json(found);
  if (path.endsWith("numbers:query")) return Response.json(rows);
  if (search !== "")
    return Response.json({
      ...CHART,
      codes: null,
      model: null,
      history: [{ period_start: "2026-11-16", quantity: 8 }],
      older_before: null,
      forecast: [],
    });
  return Response.json(CHART);
}

beforeEach(() => {
  localStorage.setItem("horizon.locale", "pt-BR");
  service = new FakeService();
  service.instead = (request) =>
    new URL(request.url).pathname.startsWith(ACCESS) ? answer(request) : undefined;
  access = {
    id: "a-1",
    requested_by: "me",
    mine: true,
    reason: "A previsão de dezembro parece alta",
    hours: 2,
    state: "open",
    requested_at: at(-1),
    answer_by: at(71),
    answered_at: at(-0.5),
    ends_at: at(1.5),
    ended_at: null,
    ended_by: null,
    reads: 0,
    max_reads: 1000,
    list_version: 3,
  };
  found = {
    loaded_at: at(-8),
    pruned_at: null,
    keys: ["item_code", "location_code"],
    series_id: SERIES,
  };
  rows = ROWS;
  asked = [];
  refusal = undefined;
});

afterEach(() => {
  localStorage.clear();
  sessionStorage.clear();
});

const press = async (id: keyof typeof ptBR) => {
  fireEvent.click(await screen.findByRole("button", { name: ptBR[id] }));
};
const type = (id: keyof typeof ptBR, value: string) => {
  const field = screen.getByLabelText(ptBR[id]);
  fireEvent.change(field, { target: { value } });
};
const open = () => openConsole(`/tenants/${ACME}/support/a-1`, service);

async function openRun() {
  await open();
  await press("support.runs");
  await press("support.settings"); // the details of the run
  await press("support.numbers");
}

async function openPlan() {
  await open();
  await press("support.plans");
  await press("support.numbers");
}

describe("the numbers of a forecast", () => {
  it("asks for nothing before the codes are sent, and sends them in the body", async () => {
    await openRun();
    await press("support.numbers.find");
    expect(asked).toEqual([]); // no item yet

    type("support.code.item_code", "SKU-1");
    type("support.code.location_code", "CD-1");
    await press("support.numbers.find");
    const table = await screen.findByRole("table", { name: /SKU-1 · CD-1/ });
    expect(asked).toEqual([
      { path: "forecast-runs/run-1/series:find", body: CODES },
      { path: `forecast-runs/run-1/series/${SERIES}` },
    ]);
    const row = (name: string) => within(table).getByRole("rowheader", { name }).closest("tr");
    expect(row("07/12/2026")).toHaveTextContent(/77.*55.*99/);
    expect(row("30/11/2026")).toHaveTextContent("1.234,5");
    expect(row("23/11/2026")).toHaveTextContent("—"); // a gap, and not a zero
    expect(within(table).getByRole("columnheader", { name: "P90" })).toBeInTheDocument();
    expect(await axeViolations()).toEqual([]);

    // Older history, a page at a time.
    fireEvent.click(await screen.findByRole("button", { name: /mais/i }));
    expect(await within(table).findByRole("rowheader", { name: "16/11/2026" })).toBeInTheDocument();
    expect(asked[2]).toEqual({ path: `forecast-runs/run-1/series/${SERIES}?before=2026-11-23` });
  });

  it("says why there is no number", async () => {
    await openRun();
    type("support.code.item_code", "SKU-1");
    found = { ...found, series_id: null };
    await press("support.numbers.find");
    expect(await screen.findByText(/exatamente estes códigos.*Item, Local\./)).toBeInTheDocument();

    found = { ...found, loaded_at: null };
    await press("support.numbers.find");
    expect(await screen.findByText(ptBR["support.numbers.runNotLoaded"])).toBeInTheDocument();

    found = { ...found, pruned_at: "2026-12-01T12:00:00Z" };
    await press("support.numbers.find");
    expect(
      await screen.findByText(/apagados por falta de uso em 01\/12\/2026/),
    ).toBeInTheDocument();

    refusal = problem(409, "support_numbers_opening");
    await press("support.numbers.find");
    expect(
      await screen.findByText(ptBR["support.error.support_numbers_opening"]),
    ).toBeInTheDocument();
  });
});

describe("the numbers of a plan", () => {
  it("shows a row for each series, and one series when it is opened", async () => {
    await openPlan();
    const forecast = (await screen.findByRole("rowheader", { name: "Previsão" })).closest("tr");
    expect(forecast).toHaveTextContent(/SKU-1.*CD-1.*—.*10.*20/);
    const plan = screen.getByRole("rowheader", { name: "Plano" }).closest("tr");
    expect(plan).toHaveTextContent(/11.*22,25/);
    expect(asked).toEqual([{ path: "plan-versions/plan-1/numbers:query", body: { limit: 50 } }]);
    expect(await axeViolations()).toEqual([]);

    await press("support.numbers.series");
    expect(await screen.findByRole("table", { name: /SKU-1 · CD-1/ })).toBeInTheDocument();
    expect(asked[1]).toEqual({ path: `forecast-runs/run-1/series/${SERIES}` }); // of the plan's run
  });

  it("asks for one item, or from an item on", async () => {
    await openPlan();
    await screen.findByRole("rowheader", { name: "Plano" });
    type("support.code.item_code", " SKU-1 ");
    await press("support.numbers.onlyItem");
    await waitFor(() => {
      expect(asked[1]?.body).toEqual({ limit: 50, item_code: "SKU-1" });
    });
    await press("support.numbers.fromItem");
    await waitFor(() => {
      expect(asked[2]?.body).toEqual({ limit: 50, from_item: "SKU-1" });
    });
  });

  it("says that a plan is not loaded and why, and that edits wait", async () => {
    rows = {
      ...ROWS,
      loaded_at: null,
      failure_code: "projection_mismatch",
      failed_at: "2026-12-01T12:00:00Z",
      periods: [],
      items: [],
    };
    await openPlan();
    const said = await screen.findByText(/não estão carregados/);
    expect(said).toHaveTextContent(/falhou em 01\/12\/2026.*\(projection_mismatch\)/);

    rows = { ...ROWS, pending: true };
    await press("support.numbers.fromItem"); // the same question is not asked again
    type("support.code.item_code", "S");
    await press("support.numbers.fromItem");
    expect(await screen.findByText(ptBR["support.numbers.pending"])).toBeInTheDocument();
  });
});

describe("what an access lets support see", () => {
  it("offers no number that an earlier approval does not cover", async () => {
    access = { ...access, list_version: 2 };
    await open();
    expect(await screen.findByText(ptBR["support.earlierList"])).toBeInTheDocument();
    await press("support.plans");
    await screen.findByRole("rowheader", { name: "plan-1" });
    expect(screen.queryByRole("button", { name: ptBR["support.numbers"] })).toBeNull();
    await press("support.runs");
    await press("support.settings");
    await screen.findByText("0.50.0");
    expect(screen.queryByRole("button", { name: ptBR["support.numbers"] })).toBeNull();
    expect(asked).toEqual([]);
  });

  it("clears the numbers when a look is refused because the access ended", async () => {
    await openPlan();
    await screen.findByRole("rowheader", { name: "Plano" });
    access = { ...access, state: "ended", ended_at: at(0), ended_by: "tenant" };
    refusal = problem(409, "support_access_wrong_state");
    await press("support.numbers.series");
    expect(await screen.findByText(ptBR["support.notOpen"])).toBeInTheDocument();
    expect(screen.queryByRole("rowheader", { name: "Plano" })).toBeNull();
  });
});
