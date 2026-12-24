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
import { answer, planApi, PLAN_ID, type GridQuery } from "./fixtures";
import { PREPARING_MS } from "./useGrid";

const PAGE = `/plans/${PLAN_ID}`;

let provider: FakeProvider;
let session: Session;
let queries: GridQuery[];
let refusals: string[]; // the codes of the next answers of the grid
let pageSize: number;

function open(path = PAGE, me = meFixture()) {
  provider.api = async (request) => {
    const { pathname } = new URL(request.url);
    if (pathname === `/api/v1/plan-versions/${PLAN_ID}/grid:query`) {
      const query = (await request.clone().json()) as GridQuery;
      queries.push(query);
      const code = refusals.shift();
      return code === undefined
        ? Response.json(answer(query, pageSize))
        : Response.json({ code }, { status: 409 });
    }
    return planApi(pathname) ?? apiFor(me)(request);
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
    expect(screen.getByRole("columnheader", { name: "04/01/27" })).toBeInTheDocument();
    expect(await row(new RegExp(ptBR["planning.outside"]))).toBeInTheDocument();
    expect(screen.getByText(ptBR["planning.noEdits"])).toBeInTheDocument();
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
    refusals = ["serving_busy"];
    fireEvent.click(button);
    expect(await screen.findByText(ptBR["planning.error.serving_busy"])).toBeInTheDocument();
    expect(await row(/Limpeza/)).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: ptBR["common.retry"] }));
    expect(await row(/Refrigerantes/)).toBeInTheDocument();
  });

  it("says that a plan is not found", async () => {
    open("/plans/other");
    const next = provider.api;
    provider.api = (request) =>
      request.url.endsWith("/plan-versions/other")
        ? Response.json({ code: "plan_version_not_found" }, { status: 404 })
        : next(request);
    expect(await screen.findByRole("alert")).toHaveTextContent(
      ptBR["planning.error.plan_version_not_found"],
    );
  });
});
