/** The plan screens inside the app: the list, and the grid of one plan with its view in the address. */
import { act, cleanup, fireEvent, screen, waitFor, within } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { Session } from "../../auth/session";
import { LOCALE_STORAGE_KEY } from "../../i18n/locales";
import { openApp } from "../../test/app";
import { axeViolations } from "../../test/axe";
import { ptBR } from "../../test/intl";
import { apiFor, meFixture } from "../../test/me";
import { fakeProvider, type FakeProvider } from "../../test/provider";
import type { Plan } from "./api";
import { answer, plan, planApi, PLAN_ID, STATUS, type GridQuery } from "./fixtures";
import { PREPARING_MS } from "./useGrid";
import { pathKey } from "./view";

const PAGE = `/plans/${PLAN_ID}`;

let provider: FakeProvider;
let session: Session;
let queries: GridQuery[];
let refusals: string[]; // the codes of the next answers of the grid
let pageSize: number;
let made: Plan; // the plan, as the API answers it
let page: Promise<void>; // what later pages and filtered views wait for

function open(path = PAGE, me = meFixture()) {
  provider.api = async (request) => {
    const { pathname } = new URL(request.url);
    if (pathname === `/api/v1/plan-versions/${PLAN_ID}/grid:query`) {
      const query = (await request.clone().json()) as GridQuery;
      queries.push(query);
      const code = refusals.shift();
      if (query.cursor !== undefined || query.filters.length > 0) await page;
      return code === undefined
        ? Response.json(answer(query, pageSize))
        : Response.json({ code }, { status: STATUS[code] ?? 409 });
    }
    return planApi(pathname, made) ?? apiFor(me)(request);
  };
  return openApp(path, session);
}

const table = () => screen.findByRole("treegrid");
const row = (name: RegExp) => screen.findByRole("row", { name });
/** Opens the panel that chooses what to show. */
const choose = async () => {
  fireEvent.click(await screen.findByText(ptBR["planning.view.title"]));
};
const press = (key: string, ctrlKey = false) =>
  fireEvent.keyDown(screen.getByRole("treegrid"), { key, ctrlKey });
/** What a screen reader reads as the current cell. */
const current = () =>
  document.getElementById(
    screen.getByRole("treegrid").getAttribute("aria-activedescendant") ?? "none",
  );

beforeEach(() => {
  localStorage.setItem(LOCALE_STORAGE_KEY, "pt-BR");
  provider = fakeProvider();
  session = new Session();
  queries = [];
  refusals = [];
  pageSize = 200;
  made = plan;
  page = Promise.resolve();
  // jsdom has no layout: without a size, nothing is on screen.
  vi.spyOn(Element.prototype, "clientHeight", "get").mockReturnValue(600);
  vi.spyOn(Element.prototype, "clientWidth", "get").mockReturnValue(1200);
});

afterEach(() => {
  vi.useRealTimers();
  cleanup();
  session.close();
  localStorage.clear();
  vi.restoreAllMocks();
});

describe("the list of plans", () => {
  it("opens from the navigation and leads to a plan's grid", async () => {
    const router = open("/");
    fireEvent.click(await screen.findByRole("link", { name: ptBR["planning.title"] }));
    fireEvent.click(await screen.findByRole("link", { name: "Janeiro" }));
    expect(await screen.findByRole("heading", { name: "Janeiro" })).toBeInTheDocument();
    expect(router.state.location.pathname).toBe(PAGE);
    expect(await axeViolations()).toEqual([]);
  });

  it("is not open to a user without the permission", async () => {
    open(PAGE, meFixture({ roles: ["another"], permissions: ["comments.write"] }));
    expect(
      await screen.findByRole("heading", { name: ptBR["access.denied.title"] }),
    ).toBeInTheDocument();
    expect(queries).toEqual([]);
  });
});

describe("the grid", () => {
  it("shows the top of the products, by the forecast's periods, in the user's format", async () => {
    open();
    const first = await row(/Bebidas/);
    expect(within(first).getByText("1.500")).toBeInTheDocument();
    expect(within(first).getByText("0,05")).toBeInTheDocument(); // small, not zero
    expect(screen.getByRole("columnheader", { name: "04/01/2027" })).toBeInTheDocument();
    expect(await row(new RegExp(ptBR["planning.outside"]))).toBeInTheDocument();
    expect(await screen.findByText(ptBR["planning.noEdits"])).toBeInTheDocument();
    expect(queries[0]).toMatchObject({
      rows: [
        { hierarchy: "product", level: 3 },
        { hierarchy: "product", level: 2 },
        { hierarchy: "product", level: 1 },
      ],
      parents: [],
    });
    expect(await axeViolations()).toEqual([]);
  });

  it("opens and closes rows, down to the items, and keeps them in the address", async () => {
    const router = open();
    fireEvent.click(await screen.findByRole("button", { name: "Abrir Bebidas" }));
    fireEvent.click(await screen.findByRole("button", { name: "Abrir Refrigerantes" }));
    const item = await row(/Cola 2 L/);
    expect(item).toHaveAttribute("aria-level", "3");
    expect(item).not.toHaveAttribute("aria-expanded");
    expect(queries.at(-1)?.parents).toEqual(["BEB", "REF"]);
    expect(router.state.location.search).toEqual({ open: [["BEB"], ["BEB", "REF"]] });

    const asked = queries.length;
    fireEvent.click(screen.getByRole("button", { name: "Fechar Bebidas" }));
    await waitFor(() => {
      expect(screen.queryByRole("row", { name: /Cola 2 L/ })).not.toBeInTheDocument();
    });
    fireEvent.click(screen.getByRole("button", { name: "Abrir Bebidas" }));
    expect(await row(/Cola 2 L/)).toBeInTheDocument();
    expect(queries).toHaveLength(asked); // already here
  });

  it("opens the row of the series that are in no node", async () => {
    open();
    fireEvent.click(
      await screen.findByRole("button", { name: `Abrir ${ptBR["planning.outside"]}` }),
    );
    await row(/Refrigerantes/);
    expect(queries.at(-1)?.parents).toEqual([null]);
  });

  it("opens at the view of its address", async () => {
    const search = new URLSearchParams({
      rows: "location.2,product.3",
      open: JSON.stringify([["SP"]]),
      filters: JSON.stringify({ "product.2": ["REF"] }),
      bucket: "month",
      first: "2027-01-04",
    });
    open(`${PAGE}?${search.toString()}`);
    expect(await row(/Bebidas/)).toHaveAttribute("aria-level", "2");
    expect(screen.getByRole("columnheader", { name: "jan. de 2027" })).toBeInTheDocument();
    expect(queries.at(-1)).toMatchObject({
      rows: [
        { hierarchy: "location", level: 2 },
        { hierarchy: "product", level: 3 },
      ],
      parents: ["SP"],
      filters: [{ hierarchy: "product", level: 2, codes: ["REF"] }],
      bucket: "month",
      first: "2027-01-04",
    });
  });

  it("changes the levels of the rows, across hierarchies", async () => {
    const router = open(`${PAGE}?open=${encodeURIComponent('[["BEB"]]')}`);
    await row(/Refrigerantes/);
    await choose();
    fireEvent.click(screen.getByRole("button", { name: "Remover Produto: SKU" }));
    fireEvent.change(await screen.findByLabelText(ptBR["planning.view.addLevel"]), {
      target: { value: "location.1" },
    });
    expect(router.state.location.search).toEqual({ rows: "product.3,product.2" }); // not yet
    fireEvent.click(screen.getByRole("button", { name: ptBR["planning.view.add"] }));
    await waitFor(() => {
      expect(router.state.location.search).toEqual({ rows: "product.3,product.2,location.1" });
    });
    fireEvent.click(await screen.findByRole("button", { name: "Abrir Bebidas" }));
    fireEvent.click(await screen.findByRole("button", { name: "Abrir SUC" }));
    expect(await row(/Loja 1/)).toBeInTheDocument();
  });

  it("filters by a code of any level, and by period", async () => {
    const router = open();
    await table();
    await choose();
    fireEvent.change(screen.getByLabelText(ptBR["planning.view.filterLevel"]), {
      target: { value: "location.2" },
    });
    await waitFor(() => {
      expect(document.querySelector("datalist option")).toHaveValue("SP");
    });
    fireEvent.change(screen.getByLabelText(ptBR["planning.view.filterCode"]), {
      target: { value: "SP" },
    });
    fireEvent.click(screen.getByRole("button", { name: ptBR["planning.view.addFilter"] }));
    await waitFor(() => {
      expect(queries.at(-1)?.filters).toEqual([{ hierarchy: "location", level: 2, codes: ["SP"] }]);
    });
    fireEvent.change(screen.getByLabelText(ptBR["planning.view.bucket"]), {
      target: { value: "month" },
    });
    expect(await screen.findByRole("columnheader", { name: "jan. de 2027" })).toBeInTheDocument();
    const first = screen.getByLabelText(ptBR["planning.view.first"]);
    fireEvent.change(first, { target: { value: "2027-01-04" } });
    fireEvent.blur(first);
    await waitFor(() => {
      expect(router.state.location.search).toEqual({
        filters: { "location.2": ["SP"] },
        bucket: "month",
        first: "2027-01-04",
      });
    });
    expect(screen.getByText(/1 filtro; meses; com datas/i)).toBeInTheDocument();
    fireEvent.click(await screen.findByRole("button", { name: "Remover Local: Estado = SP" }));
    await waitFor(() => {
      expect(queries.at(-1)?.filters).toEqual([]);
    });
  });

  it("shows one kind of demand at a time, orders first, and keeps the view when it changes", async () => {
    made = { ...plan, demand_types: ["shipment", "order"] };
    const router = open(`${PAGE}?open=${encodeURIComponent('[["BEB"]]')}`);
    await row(/Refrigerantes/);
    expect(queries.every((query) => query.demand_type === "order")).toBe(true);
    expect(screen.getByText(/^Demanda mostrada: Pedido\./)).toBeInTheDocument();
    await choose();
    fireEvent.change(screen.getByLabelText(ptBR["planning.demand"]), {
      target: { value: "shipment" },
    });
    expect(await screen.findByText(/^Demanda mostrada: Expedição\./)).toBeInTheDocument();
    expect(await row(/Refrigerantes/)).toBeInTheDocument();
    expect(queries.at(-1)).toMatchObject({ demand_type: "shipment", parents: ["BEB"] });
    expect(router.state.location.search).toEqual({ open: [["BEB"]], type: "shipment" });
    fireEvent.change(screen.getByLabelText(ptBR["planning.view.filterLevel"]), {
      target: { value: "location.2" },
    });
    await waitFor(() => {
      expect(queries.at(-1)).toMatchObject({ bucket: "quarter", demand_type: "shipment" });
    });
    expect(await axeViolations()).toEqual([]);
  });

  it("opens at the demand of its address", async () => {
    made = { ...plan, demand_types: ["order", "invoice"] };
    open(`${PAGE}?type=invoice`);
    expect(await screen.findByText(/^Demanda mostrada: Faturamento\./)).toBeInTheDocument();
    await table();
    expect(queries.map((query) => query.demand_type)).toEqual(["invoice"]);
  });

  it.each([[[]], [["pos" as const]]])("says nothing of demand for %j", async (types) => {
    made = { ...plan, demand_types: types };
    open(`${PAGE}?type=order`);
    await table();
    await choose();
    expect(screen.queryByText(/^Demanda mostrada/)).not.toBeInTheDocument();
    expect(screen.queryByLabelText(ptBR["planning.demand"])).not.toBeInTheDocument();
    expect(queries.map((query) => query.demand_type)).toEqual([undefined]);
  });

  it("learns the demand of a plan that was never opened, and shows the first", async () => {
    made = { ...plan, demand_types: null };
    refusals = ["demand_type_required"];
    open();
    await waitFor(() => {
      expect(queries).toHaveLength(1);
      made = { ...plan, demand_types: ["order", "shipment"] };
    });
    expect(await row(/Bebidas/)).toBeInTheDocument();
    expect(queries.map((query) => query.demand_type)).toEqual([undefined, "order"]);
    expect(screen.queryByRole("alert")).not.toBeInTheDocument();
  });

  it.each([
    ["shipment", /^Demanda mostrada: Expedição\. Não foi possível/],
    [undefined, undefined], // a plan without types: nothing to say
  ])(
    "says the demand of its numbers when the plan's list cannot be read: %s",
    async (type, text) => {
      // Never opened, then an API of the version before, which does not have the list.
      const older: Partial<Plan> = { ...plan };
      delete older.demand_types;
      made = older as Plan;
      open(type === undefined ? PAGE : `${PAGE}?type=${type}`);
      expect(await row(/Bebidas/)).toBeInTheDocument();
      if (text !== undefined) expect(await screen.findByText(text)).toBeInTheDocument();
      else expect(screen.queryByText(/^Demanda mostrada/)).not.toBeInTheDocument();
      expect(queries[0]?.demand_type).toBe(type);
    },
  );

  it("says that the kinds of demand could not be read, and asks again", async () => {
    made = { ...plan, demand_types: null };
    refusals = ["demand_type_required"];
    open();
    expect(await screen.findByRole("alert")).toHaveTextContent(
      ptBR["planning.error.demand_type_required"],
    );
    made = { ...plan, demand_types: ["order", "shipment"] };
    refusals = ["demand_type_required"];
    fireEvent.click(screen.getByRole("button", { name: ptBR["common.retry"] }));
    expect(await screen.findByText(/^Demanda mostrada: Pedido\./)).toBeInTheDocument();
    expect(await row(/Bebidas/)).toBeInTheDocument();
  });

  it("loads the next page inside a row", async () => {
    pageSize = 2;
    open();
    await row(/Limpeza/);
    expect(screen.queryByText(ptBR["planning.outside"])).not.toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: ptBR["common.more"] }));
    expect(await row(new RegExp(ptBR["planning.outside"]))).toBeInTheDocument();
    expect(current()).toHaveTextContent(ptBR["planning.outside"]); // the first new row
    expect(queries.at(-1)?.cursor).toBe("2");
    expect(screen.queryByRole("button", { name: ptBR["common.more"] })).not.toBeInTheDocument();
  });

  it("works by keyboard", async () => {
    open();
    await table();
    expect(current()).toHaveTextContent("Bebidas");
    press("ArrowRight"); // opens
    await row(/Refrigerantes/);
    press("ArrowDown");
    expect(current()).toHaveTextContent("Refrigerantes");
    press("Enter");
    await row(/Cola 2 L/);
    press("End");
    expect(current()).toHaveTextContent("0,05");
    press("ArrowLeft");
    expect(current()).toHaveTextContent("1.500");
    press("Home");
    press("ArrowDown");
    expect(current()).toHaveTextContent("Cola 2 L");
    press("ArrowLeft"); // to the row it is in
    expect(current()).toHaveTextContent("Refrigerantes");
    press("ArrowLeft"); // closes it
    await waitFor(() => {
      expect(screen.queryByRole("row", { name: /Cola 2 L/ })).not.toBeInTheDocument();
    });
    press("End", true);
    expect(current()).toHaveTextContent("0,05");
    press("Home");
    expect(current()).toHaveTextContent(ptBR["planning.outside"]);
  });

  it("waits for a plan's first load, says so, and shows it when it is there", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    refusals = ["grid_not_ready", "grid_not_ready"];
    open();
    expect(await screen.findByText(ptBR["planning.preparing"])).toBeInTheDocument();
    await act(() => vi.advanceTimersByTimeAsync(PREPARING_MS * 2 + 100));
    expect(await row(/Bebidas/)).toBeInTheDocument();
    expect(screen.queryByText(ptBR["planning.preparing"])).not.toBeInTheDocument();
    expect(queries).toHaveLength(3);
  });

  it("asks again by itself when the API is busy or the rate limit is reached", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    refusals = ["rate_limited", "serving_busy"];
    open();
    await waitFor(() => {
      expect(queries).toHaveLength(1);
    });
    await act(() => vi.advanceTimersByTimeAsync(8000));
    expect(await row(/Bebidas/)).toBeInTheDocument();
    expect(queries).toHaveLength(3);
  });

  it("keeps waiting for a first load through a failure that may pass", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    refusals = ["grid_not_ready", "unreachable", "workflows_unavailable"];
    open();
    await screen.findByText(ptBR["planning.preparing"]);
    await act(() => vi.advanceTimersByTimeAsync(PREPARING_MS * 3 + 100));
    expect(await row(/Bebidas/)).toBeInTheDocument();
  });

  it("reads a few open rows at a time", async () => {
    let release = () => {};
    const held = new Promise<void>((resolve) => (release = resolve));
    const paths = Array.from({ length: 9 }, (_, place) => [`W-${String(place + 1)}`]);
    const search = new URLSearchParams({
      rows: "channel.1,product.1",
      open: JSON.stringify(paths),
    });
    open(`${PAGE}?${search.toString()}`);
    const next = provider.api;
    provider.api = async (request) => {
      const answered = await next(request);
      if (queries.length > 1) await held;
      return answered;
    };
    await waitFor(() => {
      expect(queries).toHaveLength(5); // the first level, then 4 of the 9
    });
    release();
    await waitFor(() => {
      expect(new Set(queries.map((query) => pathKey(query.parents))).size).toBe(10);
    });
    expect(queries).toHaveLength(10);
  });

  it("starts again when a view comes back while a page of it was on its way", async () => {
    pageSize = 2;
    page = new Promise(() => {}); // never
    const router = open();
    await row(/Limpeza/);
    fireEvent.click(screen.getByRole("button", { name: ptBR["common.more"] }));
    await act(() => router.navigate({ to: ".", search: { filters: { "location.2": ["SP"] } } }));
    act(() => {
      router.history.back();
    });
    await waitFor(() => {
      expect(queries.at(-1)).toMatchObject({ filters: [], parents: [] });
      expect(queries.at(-1)?.cursor).toBeUndefined();
    });
    page = Promise.resolve();
    fireEvent.click(await screen.findByRole("button", { name: ptBR["common.more"] }));
    expect(await row(new RegExp(ptBR["planning.outside"]))).toBeInTheDocument();
  });

  it("keeps the rows of a failed page, and asks for the same page again", async () => {
    pageSize = 2;
    open();
    await row(/Limpeza/);
    refusals = ["serving_unavailable"];
    fireEvent.click(screen.getByRole("button", { name: ptBR["common.more"] }));
    fireEvent.click(await screen.findByRole("button", { name: ptBR["common.retry"] }));
    expect(await row(new RegExp(ptBR["planning.outside"]))).toBeInTheDocument();
    expect(screen.getByRole("row", { name: /Bebidas/ })).toBeInTheDocument();
    expect(queries.map((query) => query.cursor)).toEqual([undefined, "2", "2"]);
  });

  it("has only the visible cells in the page, and always the current one", async () => {
    open(`${PAGE}?rows=channel.1`);
    await row(/W-1$|W-1 /);
    const grid = screen.getByRole("treegrid");
    expect(grid).toHaveAttribute("aria-rowcount", "201");
    expect(within(grid).getAllByRole("row").length).toBeLessThan(40);
    grid.scrollTop = 5000;
    fireEvent.scroll(grid);
    await waitFor(() => {
      expect(within(grid).queryByText("W-3")).not.toBeInTheDocument();
    });
    expect(current()).toHaveTextContent("W-1");
  });

  it("moves to the cell that is clicked", async () => {
    open();
    fireEvent.click(within(await row(/Limpeza/)).getByText("1.501"));
    expect(current()).toHaveTextContent("1.501");
  });

  it("names a series without a customer as such, not as out of a hierarchy", async () => {
    open(`${PAGE}?rows=customer.1&bucket=quarter`);
    expect(await row(new RegExp(ptBR["planning.unset"]))).toBeInTheDocument();
    expect(screen.getByRole("columnheader", { name: "1º tri. 2027" })).toBeInTheDocument();
  });

  it("goes back through the views, but not through each row opened", async () => {
    const router = open("/plans");
    fireEvent.click(await screen.findByRole("link", { name: "Janeiro" }));
    fireEvent.click(await screen.findByRole("button", { name: "Abrir Bebidas" }));
    await row(/Refrigerantes/);
    await choose();
    fireEvent.click(screen.getByRole("button", { name: "Remover Produto: SKU" }));
    await waitFor(() => {
      expect(router.state.location.search).toEqual({ rows: "product.3,product.2" });
    });
    act(() => {
      router.history.back();
    });
    expect(await row(/Refrigerantes/)).toBeInTheDocument();
    act(() => {
      router.history.back();
    });
    expect(await screen.findByRole("link", { name: "Janeiro" })).toBeInTheDocument();
  });

  it("refuses a view that is too long for the address, and says so only there", async () => {
    const filters = {
      "product.1": Array.from({ length: 95 }, (_, place) => `${"X".repeat(55)}${String(place)}`),
    };
    const router = open(`${PAGE}?${new URLSearchParams({ filters: JSON.stringify(filters) })}`);
    const button = await screen.findByRole("button", { name: "Abrir Bebidas" });
    const before = router.state.location.href;
    fireEvent.click(button);
    expect(await screen.findByText(ptBR["planning.view.full"])).toBeInTheDocument();
    expect(router.state.location.href).toBe(before);
    await act(() => router.navigate({ to: ".", search: {} }));
    expect(screen.queryByText(ptBR["planning.view.full"])).not.toBeInTheDocument();
  });

  it("keeps the keyboard's place when a filter or a level leaves", async () => {
    open(`${PAGE}?${new URLSearchParams({ filters: '{"location.2":["SP"]}' })}`);
    await choose();
    fireEvent.click(await screen.findByRole("button", { name: "Remover Local: Estado = SP" }));
    expect(screen.getByText(ptBR["planning.view.filters"])).toHaveFocus();
    fireEvent.click(await screen.findByRole("button", { name: "Remover Produto: SKU" }));
    expect(screen.getByText(ptBR["planning.view.rows"])).toHaveFocus();
  });

  it("says why the numbers do not come, and asks again on request", async () => {
    refusals = ["grid_load_failed"];
    open();
    expect(await screen.findByRole("alert")).toHaveTextContent(
      ptBR["planning.error.grid_load_failed"],
    );
    fireEvent.click(screen.getByRole("button", { name: ptBR["common.retry"] }));
    expect(await row(/Bebidas/)).toBeInTheDocument();
  });

  it("keeps the rows that are here when those inside one fail", async () => {
    open();
    const button = await screen.findByRole("button", { name: "Abrir Bebidas" });
    refusals = ["serving_unavailable"];
    fireEvent.click(button);
    expect(await screen.findByText(ptBR["planning.error.serving_unavailable"])).toBeInTheDocument();
    expect(await row(/Limpeza/)).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: ptBR["common.retry"] }));
    expect(await row(/Refrigerantes/)).toBeInTheDocument();
  });

  it.each([
    ["plan_version_not_found", 404],
    ["validation_failed", 422], // an id that is none
  ])("says that a plan is not found: %s", async (code, status) => {
    open("/plans/other");
    const next = provider.api;
    provider.api = (request) =>
      request.url.endsWith("/plan-versions/other")
        ? Response.json({ code }, { status })
        : next(request);
    expect(await screen.findByRole("alert")).toHaveTextContent(
      ptBR["planning.error.plan_version_not_found"],
    );
  });
});
