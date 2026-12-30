/** The inventory health screen inside the app, against a synthetic API. */
import { fireEvent, screen, waitFor, within } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { Session } from "@horizon/web-kit/session";
import { axeViolations, fakeProvider, type FakeProvider } from "@horizon/web-kit/testing";

import type {
  Balances,
  Counts,
  Group,
  ItemLocation,
  Run,
  StockState,
} from "../features/inventory/api";
import { LOCALE_STORAGE_KEY } from "../i18n/locales";
import { openApp } from "../test/app";
import { ptBR } from "../test/intl";
import { apiFor, meFixture } from "../test/me";

const RUN = "0197f2f4-0000-7000-8000-000000000001";
const NORTH = "0197f2f4-0000-7000-8000-000000000002";
const PATH = `/api/v1/forecast-runs/${RUN}/inventory-health`;

function run(change: Partial<Run> = {}): Partial<Run> {
  return {
    ...{ id: RUN, scope: "default", status: "completed", as_of: "2026-12-21" },
    ...{ created_at: "2026-12-20T10:00:00Z", published_at: "2026-12-20T11:00:00Z" },
    ...change,
  };
}

const balances: Balances = {
  inventory_snapshot_id: "0197f2f4-0000-7000-8000-000000000003",
  day: "2026-12-22",
  bucket: "week",
  created_at: "2026-12-22T10:00:00Z",
  old: false,
};

function counts(change: Partial<Record<StockState, number>> = {}): Counts {
  const states = {
    ...{ out_of_stock: 0, at_risk: 0, excess: 0, healthy: 0, no_balance: 0, no_levels: 0 },
    ...change,
  };
  const item_locations = Object.values(states).reduce((sum, count) => sum + count, 0);
  return { ...states, item_locations, median_coverage_days: null };
}

const group = (
  code: string | null,
  change: Partial<Record<StockState, number>>,
  coverage: number | null,
): Group => ({
  ...counts(change),
  median_coverage_days: coverage,
  code,
});

function item(change: Partial<ItemLocation>): ItemLocation {
  return {
    ...{ item_code: "P1", location_code: "L1", demand_type: null, segment: "AX", state: "at_risk" },
    ...{
      on_hand: 45,
      in_transit: null,
      on_order: null,
      allocated: 5,
      blocked: null,
      available: 40,
      position: 40,
    },
    ...{ daily_demand: 20, coverage_days: 2, lead_time_days: 14, review_days: 7 },
    ...{ reorder_point: 310, order_up_to: 450, gap: 270, gap_days: 13.5, uncomputed: null },
    ...change,
  };
}

const groups = [
  group("AX", { out_of_stock: 1, at_risk: 2, excess: 3, healthy: 1234 }, 19.25),
  group("CZ", { excess: 4, no_balance: 1 }, 1),
  group(null, { no_levels: 5 }, null),
];
const total = {
  ...counts({
    ...{ out_of_stock: 1, at_risk: 2, excess: 7, healthy: 1234, no_balance: 1, no_levels: 5 },
  }),
  median_coverage_days: 18,
};

let provider: FakeProvider;
let session: Session;
let runs: Partial<Run>[];
let asked: { path: string; query: Record<string, string> }[];
let health: (query: Record<string, string>) => Response;
let list: (query: Record<string, string>) => Response;

const refusal = (status: number, code: string) => Response.json({ code }, { status });
const ofHealth = (items: Group[], change: Partial<Balances> = {}, next: string | null = null) =>
  Response.json({ balances: { ...balances, ...change }, total, items, next_cursor: next });
const ofList = (items: ItemLocation[], next: string | null = null) =>
  Response.json({ balances, items, next_cursor: next });

function open(path = "/inventory", me = meFixture()) {
  provider.api = (request) => {
    const { pathname, searchParams } = new URL(request.url);
    if (pathname === "/api/v1/forecast-runs")
      return Response.json({ items: runs, next_cursor: null });
    if (!pathname.includes("/inventory-health")) return apiFor(me)(request);
    const query = Object.fromEntries(searchParams);
    asked.push({ path: pathname, query });
    return pathname.endsWith("/item-locations") ? list(query) : health(query);
  };
  return openApp(path, session);
}

const state = (name: string) => ptBR[`inventory.state.${name}` as keyof typeof ptBR];
const countLink = (name: string, of: string) =>
  screen.findByRole("link", { name: new RegExp(`^${state(name)}, ${of}: `) });
const rowOf = async (name: string) =>
  (await screen.findByRole("rowheader", { name })).closest("tr") as HTMLTableRowElement;
const cells = (row: HTMLElement) =>
  within(row)
    .getAllByRole("cell")
    .map((cell) => cell.textContent);
const press = (name: string) => {
  fireEvent.click(screen.getByRole("button", { name }));
};

beforeEach(() => {
  vi.setSystemTime(new Date("2026-12-25T12:00:00Z"));
  localStorage.setItem(LOCALE_STORAGE_KEY, "pt-BR");
  provider = fakeProvider();
  session = new Session();
  runs = [run()];
  asked = [];
  health = () => ofHealth(groups);
  list = () => ofList([item({})]);
});

afterEach(() => {
  vi.useRealTimers();
  session.close();
  localStorage.clear();
});

describe("the inventory health screen", () => {
  it("flags excess and stockout risk, by segment, with the coverage", async () => {
    open();
    expect(cells(await rowOf("AX"))).toEqual([
      "1.240",
      "1",
      "2",
      "3",
      "1.234",
      "0",
      "0",
      "19,3 dias",
    ]);
    expect(cells(await rowOf("CZ"))).toEqual(["5", "0", "0", "4", "0", "1", "0", "1 dia"]);
    expect(cells(await rowOf(ptBR["inventory.total"]))[2]).toBe("2");
    expect(asked).toEqual([{ path: PATH, query: { by: "segment", limit: "50" } }]);
    expect(screen.getByText(/Previsão publicada, a partir de 21\/12\/2026/)).toHaveTextContent(
      "Saldos de 22/12/2026 (há 3 dias).",
    );
    expect(screen.queryByText(ptBR["inventory.old"], { exact: false })).not.toBeInTheDocument();
    expect(await axeViolations()).toEqual([]);
  });

  it("says what has stock and is not in the forecast, and leads nowhere from there", async () => {
    open();
    const row = await rowOf(ptBR["inventory.notInRun"]);
    expect(cells(row)[6]).toBe("5");
    expect(within(row).queryByRole("link")).not.toBeInTheDocument();
  });

  it("opens the item-locations behind a count, the worst first as the API lists them", async () => {
    list = () => ofList([item({}), item({ item_code: "P2", gap_days: null })]);
    const router = open();
    fireEvent.click(await countLink("at_risk", "AX"));
    const heading = await screen.findByRole("heading", { name: "Em risco, segmento AX" });
    expect(heading).toHaveFocus();
    expect(router.state.location.search).toEqual({ state: "at_risk", group: "AX" });
    const row = await rowOf("P1");
    expect(cells(row).slice(0, 7)).toEqual([
      "L1",
      state("at_risk"),
      "40",
      "–",
      "310",
      "450",
      "2 dias",
    ]);
    expect(
      screen
        .getAllByRole("rowheader")
        .slice(-2)
        .map((one) => one.textContent),
    ).toEqual(["P1", "P2"]);
    expect(asked.slice(1)).toEqual([
      { path: `${PATH}/item-locations`, query: { state: "at_risk", segment: "AX", limit: "50" } },
    ]); // and the groups are not read again

    press("Detalhes: item P1, local L1");
    expect(
      screen.getByText(/está 270 abaixo do ponto de pedido \(13,5 dias de demanda\)/),
    ).toBeInTheDocument();
    expect(screen.getAllByText(ptBR["inventory.notSent"])).toHaveLength(3); // blocked and in transit
    expect(screen.getByRole("button", { name: "Ocultar: item P1, local L1" })).toHaveAttribute(
      "aria-expanded",
      "true",
    );
    expect(await axeViolations()).toEqual([]);

    press(ptBR["inventory.closeList"]);
    await waitFor(() => {
      expect(screen.queryByRole("heading", { name: /^Em risco/ })).not.toBeInTheDocument();
    });
    expect(screen.getByRole("heading", { name: ptBR["inventory.by.segment.title"] })).toHaveFocus();
  });

  it("narrows the groups to a segment, by location, and takes it back", async () => {
    health = (query) =>
      ofHealth(query.by === "location" ? [group("L1", { at_risk: 2 }, 3)] : groups);
    const router = open();
    fireEvent.click(await screen.findByRole("link", { name: "AX" }));
    const heading = await screen.findByRole("heading", {
      name: ptBR["inventory.by.location.title"],
    });
    await waitFor(() => {
      expect(asked.at(-1)?.query).toEqual({ by: "location", segment: "AX", limit: "50" });
    });
    expect(heading).toHaveFocus();

    fireEvent.click(await countLink("at_risk", "L1"));
    await screen.findByRole("heading", { name: "Em risco, segmento AX, local L1" });
    expect(asked.at(-1)?.query).toEqual({
      ...{ state: "at_risk", segment: "AX", location_code: "L1", limit: "50" },
    });

    press("Só o segmento AX: remover");
    await waitFor(() => {
      expect(router.state.location.search).toEqual({ by: "location" });
    });
  });

  it("keeps the focus on the button that changes the grouping", async () => {
    open();
    const button = await screen.findByRole("button", { name: ptBR["inventory.by.location"] });
    button.focus();
    fireEvent.click(button);
    await waitFor(() => {
      expect(button).toHaveAttribute("aria-pressed", "true");
    });
    expect(button).toHaveFocus();
  });

  it("has everything that acts among the stops of the Tab key, in the order it is read", async () => {
    open("/inventory?state=at_risk&group=AX");
    await rowOf("P1");
    const main = screen.getByRole("main");
    const stops = [
      ...main.querySelectorAll<HTMLElement>("a, button, input, select, [tabindex]"),
    ].filter((one) => one.tabIndex >= 0);
    const names = stops.map((one) => one.getAttribute("aria-label") ?? one.textContent);
    expect(names.slice(0, 4)).toEqual([
      ptBR["simulations.title"],
      ptBR["inventory.by.segment"],
      ptBR["inventory.by.location"],
      "Sem estoque, Total: 1",
    ]);
    expect(names.indexOf("Em risco, AX: 2")).toBeLessThan(names.indexOf("Excesso, AX: 3"));
    expect(names.slice(-3)).toEqual([
      ptBR["inventory.find"],
      ptBR["inventory.closeList"],
      "Detalhes: item P1, local L1",
    ]);
  });

  it("says when the list is of newer balances than the counts, and reads both again", async () => {
    const newer = { ...balances, inventory_snapshot_id: NORTH, day: "2026-12-23" };
    list = () => Response.json({ balances: newer, items: [item({})], next_cursor: null });
    open("/inventory?state=at_risk");
    expect(await screen.findByText(ptBR["inventory.differs"])).toBeInTheDocument();
    health = () => ofHealth(groups, newer);
    press(ptBR["inventory.readAgain"]);
    expect(await screen.findByText(/Saldos de 23\/12\/2026/)).toBeInTheDocument();
    await rowOf("P1");
    expect(screen.queryByText(ptBR["inventory.differs"])).not.toBeInTheDocument();
    expect(screen.getByRole("heading", { name: "Em risco" })).toHaveFocus();
  });

  it("keeps the focus on the item's field when it is cleared", async () => {
    const router = open("/inventory?item=P1");
    await rowOf("P1");
    const field = screen.getByLabelText(ptBR["inventory.item"]);
    expect(field).toHaveValue("P1");
    field.focus();
    fireEvent.change(field, { target: { value: "" } });
    fireEvent.submit(screen.getByRole("search"));
    await waitFor(() => {
      expect(router.state.location.search).toEqual({});
    });
    await waitFor(() => {
      expect(screen.queryByRole("rowheader", { name: "P1" })).not.toBeInTheDocument();
    });
    expect(field).toHaveFocus();
  });

  it("shows an item wherever it is, whatever its state", async () => {
    list = (query) => ofList(query.item_code === "42" ? [item({ item_code: "42" })] : []);
    const router = open();
    const field = await screen.findByLabelText(ptBR["inventory.item"]);
    fireEvent.change(field, { target: { value: " 42 " } });
    press(ptBR["inventory.find"]);
    await rowOf("42");
    expect(asked.at(-1)?.query).toEqual({ item_code: "42", limit: "50" });
    expect(router.state.location.search).toEqual({ item: "42" });

    fireEvent.change(screen.getByLabelText(ptBR["inventory.item"]), { target: { value: "x" } });
    press(ptBR["inventory.find"]);
    expect(await screen.findByText(ptBR["inventory.itemNotFound"])).toBeInTheDocument();
  });

  it.each([
    [{ state: "no_levels", uncomputed: "not_in_run" }, ptBR["inventory.reason.not_in_run"]],
    [{ state: "no_levels", uncomputed: "no_lead_time" }, ptBR["inventory.reason.no_lead_time"]],
    [{ state: "no_levels", uncomputed: "a_later_one" }, ptBR["inventory.reason.other"]],
    [{ state: "no_balance", on_hand: null, allocated: null }, ptBR["inventory.why.no_balance"]],
    [{ state: "healthy" }, ptBR["inventory.why.healthy"]],
    [{ state: "excess", gap: 3, gap_days: null }, /passa 3 do nível máximo, e não há demanda/],
    [{ state: "out_of_stock", gap: 40 }, /abaixo do ponto de pedido em 40\./],
    [
      { state: "out_of_stock", gap: 0, gap_days: 0 },
      /O que está em trânsito cobre o ponto de pedido/,
    ],
  ] as const)("says why an item-location is as it is: %o", async (change, words) => {
    list = () => ofList([item({ ...change, location_code: null })]);
    open("/inventory?item=P1");
    fireEvent.click(await screen.findByRole("button", { name: "Detalhes: item P1" }));
    expect(screen.getByText(words)).toBeInTheDocument();
    expect(screen.getByRole("cell", { name: ptBR["inventory.allLocations"] })).toBeInTheDocument();
  });

  it("warns about old balances, and still shows them", async () => {
    health = () => ofHealth(groups, { old: true, day: "2026-12-01" });
    open();
    expect(await screen.findByText(ptBR["inventory.old"], { exact: false })).toBeInTheDocument();
    expect(screen.getByText(/há 24 dias/)).toBeInTheDocument();
    expect(screen.getByRole("link", { name: ptBR["inventory.send"] })).toHaveAttribute(
      "href",
      "/data/uploads",
    );
    expect(cells(await rowOf("AX"))[1]).toBe("1");
  });

  it("asks for the next page, and starts again when newer balances replaced the ones listed", async () => {
    list = (query) =>
      query.cursor === undefined ? ofList([item({})], "next") : refusal(400, "invalid_cursor");
    open("/inventory?state=at_risk");
    await rowOf("P1");
    press(ptBR["common.more"]);
    expect(await screen.findByText(ptBR["inventory.error.invalid_cursor"])).toBeInTheDocument();
    list = () => ofList([item({ item_code: "P9" })]);
    press(ptBR["inventory.readAgain"]);
    await rowOf("P9");
    expect(screen.getByRole("heading", { name: "Em risco" })).toHaveFocus();
    expect(screen.queryByRole("rowheader", { name: "P1" })).not.toBeInTheDocument();
  });

  it("offers a file to send while there are no balances", async () => {
    health = () => refusal(409, "inventory_balances_missing");
    open("/inventory?state=excess");
    const alert = await screen.findByRole("alert");
    expect(alert).toHaveTextContent(ptBR["inventory.error.inventory_balances_missing"]);
    expect(within(alert).getByRole("link")).toHaveAttribute("href", "/data/uploads");
    expect(await axeViolations()).toEqual([]);
  });

  it("goes back to segments when the forecast has no locations", async () => {
    health = (query) =>
      query.by === "location" ? refusal(422, "unknown_grouping") : ofHealth(groups);
    const router = open("/inventory?by=location&segment=AX");
    const alert = await screen.findByText(ptBR["inventory.error.unknown_grouping"]);
    fireEvent.click(within(alert.parentElement as HTMLElement).getByRole("button"));
    await rowOf("AX");
    expect(router.state.location.search).toEqual({ segment: "AX" });
  });

  it("tries again when the system is busy", async () => {
    health = () => refusal(503, "serving_busy");
    open();
    expect(await screen.findByText(ptBR["inventory.error.serving_busy"])).toBeInTheDocument();
    health = () => ofHealth(groups);
    press(ptBR["common.retry"]);
    await rowOf("AX");
  });

  it("takes the published forecast of a scope, and lets another be chosen", async () => {
    runs = [
      run({ id: "0197f2f4-0000-7000-8000-000000000009", published_at: null, as_of: "2026-12-28" }),
      run({ id: "0197f2f4-0000-7000-8000-000000000008", as_of: "2026-12-14" }),
      ...[run(), run({ id: NORTH, scope: "north" })],
    ];
    const router = open();
    await rowOf("AX");
    expect(asked[0]?.path).toBe(PATH);
    fireEvent.change(screen.getByLabelText(ptBR["inventory.scope"]), {
      target: { value: "north" },
    });
    await waitFor(() => {
      expect(asked.at(-1)?.path).toContain(NORTH);
    });
    expect(router.state.location.search).toEqual({ scope: "north" });
  });

  it("says when there is no published forecast", async () => {
    runs = [run({ published_at: null })];
    open();
    expect(await screen.findByText(ptBR["inventory.noRun"], { exact: false })).toBeInTheDocument();
    expect(asked).toEqual([]);
  });

  it("is closed to whoever may not read the data", async () => {
    open("/inventory", meFixture({ roles: ["another"], permissions: ["comments.write"] }));
    expect(
      await screen.findByRole("heading", { name: ptBR["access.denied.title"] }),
    ).toBeInTheDocument();
    expect(asked).toEqual([]);
  });
});
