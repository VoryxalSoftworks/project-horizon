/** Starting a forecast run inside the app, and the list that follows it. */
import { act, fireEvent, screen, waitFor, within } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { Session } from "@horizon/web-kit/session";
import { axeViolations, fakeProvider, type FakeProvider } from "@horizon/web-kit/testing";

import { grain } from "../features/data/fixtures";
import type { Data, Inventory, Run } from "../features/forecasting/api";
import { run as review } from "../features/forecasting/fixtures";
import type { RunRequest } from "../features/forecasting/newRun";
import { LATE_MS } from "../features/forecasting/RunsPage";
import { OFTEN_MS, SELDOM_MS } from "../features/forecasting/useFollowedRuns";
import { LOCALE_STORAGE_KEY } from "../i18n/locales";
import { openApp } from "../test/app";
import { ptBR } from "../test/intl";
import { apiFor, meFixture } from "../test/me";

const PATH = "/forecast-runs/new";
const NEW = "0c798fbf-ef09-4423-b3b8-986b84380a99";
const planner = meFixture({
  roles: ["planning-admin"],
  permissions: ["data.read", "data.ingest", "forecast_runs.start"],
});

let provider: FakeProvider;
let session: Session;
let data: Data[];
let runs: Run[];
let inventory: Inventory[];
let sent: { body: RunRequest; key: string | null }[];
let refusals: string[]; // the codes of the next answers to a start or a cancellation
let cancelled: string[]; // the runs asked to stop

const balances = (change: Partial<Inventory> = {}): Inventory => ({
  id: "01a2a000-0000-7000-8000-0000000000bb",
  grain: { keys: ["item_code", "location_code"], bucket: "week" },
  version: 3,
  created_at: "2026-12-20T12:00:00Z",
  first_day: "2025-01-06",
  last_day: "2026-12-14",
  ...change,
});
const listed = (change: Partial<Run>): Run => ({ ...review, ...change });

function open(path = PATH, me = planner) {
  provider.api = async (request) => {
    const { pathname } = new URL(request.url);
    if (pathname === "/api/v1/data-readiness")
      return Response.json({ score: 82, as_of: "2026-12-24", grains: data });
    if (pathname === "/api/v1/inventory-snapshots")
      return Response.json({ items: inventory, next_cursor: null });
    if (pathname === "/api/v1/forecast-runs" && request.method === "POST") {
      sent.push({
        body: (await request.json()) as RunRequest,
        key: request.headers.get("Idempotency-Key"),
      });
      const code = refusals.shift();
      if (code !== undefined) return Response.json({ code }, { status: 503 });
      return Response.json({ id: NEW }, { status: 202 });
    }
    if (pathname === "/api/v1/forecast-runs")
      return Response.json({ items: runs, next_cursor: null });
    if (pathname.endsWith(":cancel") && request.method === "POST") {
      const code = refusals.shift();
      if (code !== undefined) return Response.json({ code }, { status: 409 });
      const id = pathname.slice("/api/v1/forecast-runs/".length, -":cancel".length);
      cancelled.push(id);
      return Response.json({ id }, { status: 202 });
    }
    const one = runs.find(({ id }) => pathname === `/api/v1/forecast-runs/${id}`);
    if (one !== undefined) return Response.json({ ...one, accuracy: null, projected: false });
    if (pathname.startsWith("/api/v1/forecast-runs/"))
      return Response.json({ code: "run_not_found" }, { status: 404 });
    return apiFor(me)(request);
  };
  return openApp(path, session);
}

const reads = (id: string) =>
  provider.apiRequests.filter(({ url }) => new URL(url).pathname.endsWith(`/forecast-runs/${id}`))
    .length;
const button = (id: "start" | "startAnyway") =>
  screen.findByRole("button", { name: ptBR[`forecast.new.${id}`] });
const field = (name: RegExp) => screen.getByRole("combobox", { name });
const pass = (time: number) => act(() => vi.advanceTimersByTimeAsync(time));

beforeEach(() => {
  vi.useFakeTimers({ toFake: ["Date"], now: new Date(2026, 11, 24, 12) });
  localStorage.setItem(LOCALE_STORAGE_KEY, "pt-BR");
  provider = fakeProvider();
  session = new Session();
  data = [grain()]; // weekly, from 2025-01-06 to 2026-12-14
  runs = [];
  inventory = [];
  sent = [];
  refusals = [];
  cancelled = [];
});

afterEach(() => {
  vi.useRealTimers();
  session.close();
  localStorage.clear();
});

describe("the form", () => {
  it("starts a run of twelve months right after the data, and opens the list", async () => {
    const router = open();
    const start = await button("start");
    expect(field(/^Dados/)).toHaveDisplayValue("Por semana, de 06/01/2025 a 14/12/2026 (versão 1)");
    expect(field(/^Primeira semana/)).toHaveDisplayValue("21/12/2026, logo depois dos dados");
    expect(field(/^Até quando/)).toHaveDisplayValue("12 meses");
    expect(
      screen.getByText("Previsão de 30 séries, de 21/12/2026 a 19/12/2027."),
    ).toBeInTheDocument();
    expect(screen.getByText(/medido só no início: 13 semanas/)).toBeInTheDocument();
    expect(screen.getByText(/^Usa 102 semanas de histórico/)).toBeInTheDocument();
    expect(screen.getByText(ptBR["forecast.new.firstPublished"])).toBeInTheDocument();
    expect(await axeViolations()).toEqual([]);

    fireEvent.click(start);
    expect(await screen.findByText(ptBR["forecast.asked"])).toBeInTheDocument();
    expect(router.state.location).toMatchObject({
      pathname: "/forecast-runs",
      search: { started: NEW },
    });
    expect(sent).toHaveLength(1);
    expect(sent[0]?.body).toEqual({
      snapshot_id: grain().snapshot_id,
      scope: "default",
      as_of: "2026-12-21",
      horizon: 52,
      window: 102,
      backtest: { horizon: 13, step: 13, decision_lag: [5, 13], origins: 4 },
    });
  });

  it("offers the other data, the current period and other lengths", async () => {
    const monthly = grain({
      grain: { keys: ["item_code"], bucket: "month" },
      snapshot_id: "01a2a000-0000-7000-8000-0000000000aa",
      first_period: "2024-01-01",
      last_period: "2026-10-01",
    });
    data = [grain(), monthly];
    open();
    await button("start");
    fireEvent.change(field(/^Dados/), { target: { value: monthly.snapshot_id } });
    expect(field(/^Dados/)).toHaveDisplayValue(/^Por mês, .*: Código do item$/);
    expect(screen.queryByText(/^Não há dados de/)).not.toBeInTheDocument();
    fireEvent.change(field(/^Primeiro mês/), { target: { value: "2026-12-01" } });
    expect(screen.getByText(/^Não há dados de 01\/11\/2026 a 30\/11\/2026/)).toBeInTheDocument();
    fireEvent.change(field(/^Até quando/), { target: { value: "3" } });
    expect(screen.queryByText(/medido só no início/)).not.toBeInTheDocument(); // all of it is measured
    fireEvent.click(await button("start"));
    await screen.findByText(ptBR["forecast.asked"]);
    expect(sent[0]?.body).toMatchObject({ as_of: "2026-12-01", horizon: 3, window: 35 });
  });

  it("says how much history is missing, and starts nothing", async () => {
    data = [grain({ first_period: "2026-09-14" })]; // 14 weeks, of the 27 that one test needs
    open();
    expect(await button("start")).toBeDisabled();
    expect(screen.getByText(/Faltam 13 semanas\.$/)).toBeInTheDocument();
  });

  it("leads to the uploads when there is no data", async () => {
    data = [grain({ first_period: null, last_period: null })];
    open();
    expect(await screen.findByText(ptBR["forecast.new.noData"])).toBeInTheDocument();
    expect(screen.getByRole("link", { name: ptBR["data.browser.uploads"] })).toHaveAttribute(
      "href",
      "/data/uploads",
    );
    data = [grain()]; // the file just loaded is ready
    fireEvent.click(screen.getByRole("button", { name: ptBR["data.upload.refresh"] }));
    expect(await button("start")).toBeEnabled();
  });

  it("counts one missing period in the singular", async () => {
    data = [grain({ first_period: "2026-06-22" })]; // 26 weeks
    open();
    expect(await screen.findByText(/Falta 1 semana\.$/)).toBeInTheDocument();
  });

  it("leaves out a period that has not ended, and says so", async () => {
    vi.setSystemTime(new Date(2026, 11, 17, 12)); // in the week of the data's last period
    open();
    await button("start");
    expect(field(/^Primeira semana/)).toHaveDisplayValue("14/12/2026, o período atual");
    expect(screen.getByText(ptBR["forecast.new.partial"])).toBeInTheDocument();
  });

  it("asks again when another forecast was published since the page was opened", async () => {
    open();
    const start = await button("start");
    runs = [listed({ as_of: "2027-01-04" })];
    fireEvent.click(start);
    expect(await screen.findByRole("alert")).toHaveTextContent(ptBR["forecast.new.moved"]);
    expect(screen.getByText(/^Ela não será publicada: .* 04\/01\/2027/)).toBeInTheDocument();
    expect(sent).toEqual([]);
    fireEvent.click(start);
    await screen.findByText(ptBR["forecast.asked"]);
    expect(sent).toHaveLength(1);
  });

  it("does not take a run with an inventory snapshot for the same", async () => {
    runs = [
      listed({
        snapshot_id: grain().snapshot_id,
        as_of: "2026-12-21",
        horizon: 52,
        inventory_snapshot_id: "01a2a000-0000-7000-8000-0000000000bb",
      }),
    ];
    open();
    fireEvent.click(await button("start"));
    await screen.findByText(ptBR["forecast.asked"]);
    expect(sent).toHaveLength(1);
  });

  it("offers the newest stock balances that fit, and uses them only when asked", async () => {
    const later = { first_day: "2027-01-04", last_day: "2027-01-04" }; // of no period it reads
    inventory = [
      balances({ id: "later", ...later }),
      balances(),
      balances({ id: "older", version: 2 }),
    ];
    runs = [
      listed({ inventory_snapshot_id: "01a2a000-0000-7000-8000-0000000000cc" }),
      listed({
        id: "same data",
        snapshot_id: grain().snapshot_id,
        as_of: "2026-12-21",
        horizon: 52,
      }),
    ];
    open();
    const start = await button("start");
    const use = screen.getByRole("checkbox", { name: ptBR["forecast.new.inventory"] });
    expect(use).not.toBeChecked();
    expect(use).toHaveAccessibleDescription(
      /: por semana, de 06\/01\/2025 a 14\/12\/2026 \(versão 3\)\./,
    );
    fireEvent.click(use);
    expect(use).toBeChecked();
    expect(await axeViolations()).toEqual([]);
    fireEvent.click(start); // the same run without the balances is another one
    await screen.findByText(ptBR["forecast.asked"]);
    expect(sent.map(({ body }) => body.inventory_snapshot_id)).toEqual([balances().id]);
  });

  it("says that the balances are left out until they are chosen", async () => {
    inventory = [balances()];
    runs = [listed({ inventory_snapshot_id: balances().id })];
    open();
    await button("start");
    expect(screen.getByText(ptBR["forecast.new.noInventory"])).toBeInTheDocument();
    fireEvent.click(screen.getByRole("checkbox"));
    expect(screen.queryByText(ptBR["forecast.new.noInventory"])).not.toBeInTheDocument();
  });

  it("asks again before it repeats a run with the same balances", async () => {
    inventory = [balances()];
    runs = [
      listed({
        snapshot_id: grain().snapshot_id,
        as_of: "2026-12-21",
        horizon: 52,
        inventory_snapshot_id: balances().id,
      }),
    ];
    open();
    const start = await button("start");
    fireEvent.click(screen.getByRole("checkbox"));
    fireEvent.click(start);
    expect(await screen.findByRole("alert")).toHaveTextContent(/previsão com os mesmos dados/);
    expect(sent).toEqual([]);
  });

  it("offers no balances when none fits the data", async () => {
    inventory = [balances({ grain: { keys: ["item_code"], bucket: "week" } })];
    data = [grain({ grain: { keys: ["item_code", "location_code"], bucket: "week" } })];
    open();
    await button("start");
    expect(screen.queryByRole("checkbox")).not.toBeInTheDocument();
  });

  it("says which forecast it replaces, and that it leaves the inventory out", async () => {
    runs = [listed({ inventory_snapshot_id: "01a2a000-0000-7000-8000-0000000000bb" })];
    open();
    expect(await screen.findByText(/substitui a previsão de 13\/12\/2026/)).toBeInTheDocument();
    expect(screen.getByText(ptBR["forecast.new.noInventory"])).toBeInTheDocument();
  });

  it("says that a run which starts before the published one is not published", async () => {
    runs = [listed({ as_of: "2026-12-28" })];
    open();
    expect(await screen.findByText(/^Ela não será publicada: .* 28\/12\/2026/)).toBeInTheDocument();
  });

  it("asks again before it repeats a run", async () => {
    open();
    const start = await button("start");
    // Started by someone else since this page was opened.
    runs = [
      listed({
        snapshot_id: grain().snapshot_id,
        as_of: "2026-12-21",
        horizon: 52,
        status: "running",
        published_at: null,
      }),
    ];
    fireEvent.click(start);
    expect(await screen.findByRole("alert")).toHaveTextContent(
      /está em andamento uma previsão com os mesmos dados/,
    );
    expect(screen.getByRole("link", { name: "Abrir essa previsão" })).toHaveAttribute(
      "href",
      `/forecast-runs/${review.id}`,
    );
    expect(sent).toEqual([]);
    fireEvent.change(field(/^Até quando/), { target: { value: "6" } });
    expect(await button("start")).toBeInTheDocument(); // another run: nothing to confirm
    fireEvent.change(field(/^Até quando/), { target: { value: "12" } });
    fireEvent.click(await button("startAnyway"));
    await screen.findByText(ptBR["forecast.asked"]);
    expect(sent).toHaveLength(1);
  });

  it("sends the same key again after a refusal, and one request for two clicks", async () => {
    refusals = ["workflows_unavailable"];
    open();
    const start = await button("start");
    fireEvent.click(start);
    fireEvent.click(start);
    expect(await screen.findByRole("alert")).toHaveTextContent(
      ptBR["forecast.error.workflows_unavailable"],
    );
    expect(sent).toHaveLength(1);
    fireEvent.click(start);
    await screen.findByText(ptBR["forecast.asked"]);
    expect(sent).toHaveLength(2);
    expect(sent[1]).toEqual(sent[0]);
    expect(sent[0]?.key).toMatch(/^[0-9a-f-]{36}$/);
  });

  it.each(["run_limit_reached", "too_many_series"] as const)(
    "says why a start is refused by a cap, and keeps the form: %s",
    async (code) => {
      refusals = [code];
      open();
      fireEvent.change(await screen.findByLabelText(/^Até quando/), { target: { value: "6" } });
      fireEvent.click(await button("start"));
      const alert = await screen.findByRole("alert");
      expect(alert).toHaveTextContent(ptBR[`forecast.error.${code}`]);
      const list = within(alert).queryByRole("link");
      if (code === "run_limit_reached") expect(list).toHaveAttribute("href", "/forecast-runs");
      else expect(list).toBeNull();
      expect(field(/^Até quando/)).toHaveValue("6");
      expect(await axeViolations()).toEqual([]);
    },
  );

  it("is only for who may start a run", async () => {
    runs = [listed({})];
    open(PATH, meFixture());
    expect(
      await screen.findByRole("heading", { name: ptBR["access.denied.title"] }),
    ).toBeInTheDocument();
    expect(provider.apiRequests.some(({ url }) => url.includes("data-readiness"))).toBe(false);
    fireEvent.click(screen.getByRole("link", { name: ptBR["review.navLabel"] }));
    await screen.findByRole("table");
    expect(screen.queryByRole("link", { name: ptBR["forecast.new.title"] })).toBeNull();
  });
});

describe("the list", () => {
  beforeEach(() => {
    vi.useFakeTimers({
      toFake: ["Date", "setTimeout", "clearTimeout"],
      now: new Date("2026-12-24T12:00:00Z"),
      shouldAdvanceTime: true,
    });
  });

  const started = listed({
    id: NEW,
    as_of: "2026-12-21",
    status: "running",
    created_at: "2026-12-24T12:00:01Z",
    finished_at: null,
    published_at: null,
  });
  const rowOf = (id: string) =>
    screen
      .getAllByRole("row")
      .find((row) => row.querySelector(`a[href="/forecast-runs/${id}"]`) !== null);

  it("follows the run just started until it is published, and then reads no more", async () => {
    const before = listed({});
    runs = [before];
    open(`/forecast-runs?started=${NEW}`);
    expect(await screen.findByText(ptBR["forecast.asked"])).toBeInTheDocument();
    expect(reads(before.id)).toBe(0); // published: it does not change

    for (const [change, state, words] of [
      [{}, "running", /está em andamento/],
      [{ status: "completed", finished_at: "2026-12-24T12:00:20Z" }, "publishing", /está sendo/],
      [
        { status: "completed", published_at: "2026-12-24T12:00:30Z" },
        "published",
        /12\/2026 foi publicada/,
      ],
    ] as const) {
      runs = [{ ...started, ...change }, before];
      await pass(OFTEN_MS);
      expect(await screen.findByText(words)).toBeInTheDocument();
      expect(
        within(rowOf(NEW) as HTMLElement).getByText(ptBR[`forecast.state.${state}`]),
      ).toBeVisible();
    }
    expect(rowOf(before.id)).toBeDefined();
    expect(screen.getByText("Mostrando 2")).toBeInTheDocument();
    expect(await axeViolations()).toEqual([]);
    const done = reads(NEW);
    await pass(SELDOM_MS * 3);
    expect(reads(NEW)).toBe(done);
  });

  it("says that a run has not started after two minutes, and reads less often after five", async () => {
    open(`/forecast-runs?started=${NEW}`);
    await screen.findByText(ptBR["forecast.asked"]);
    expect(reads(NEW)).toBeGreaterThan(0); // at once: it may be there already
    await pass(LATE_MS + OFTEN_MS);
    expect(await screen.findByText(ptBR["forecast.askedLongAgo"])).toBeInTheDocument();
    await pass(3 * 60_000);
    const before = reads(NEW);
    await pass(SELDOM_MS * 2);
    expect(reads(NEW) - before).toBeLessThanOrEqual(3);
    expect(reads(NEW) - before).toBeGreaterThanOrEqual(1);
  });

  it("remembers since when it waits, when the page is opened again", async () => {
    const router = open("/forecast-runs");
    await screen.findByText(ptBR["review.runs.empty"]);
    const state = { startedAt: Date.now() - LATE_MS };
    await act(() => router.navigate({ to: "/forecast-runs", search: { started: NEW }, state }));
    expect(await screen.findByText(ptBR["forecast.askedLongAgo"])).toBeInTheDocument();
  });

  it("reads nothing while the page is hidden", async () => {
    runs = [started];
    open("/forecast-runs");
    await screen.findByRole("table");
    const hidden = vi.spyOn(document, "hidden", "get").mockReturnValue(true);
    await pass(OFTEN_MS * 3);
    expect(reads(NEW)).toBe(0);
    hidden.mockReturnValue(false);
    await pass(OFTEN_MS);
    await waitFor(() => {
      expect(reads(NEW)).toBe(1);
    });
  });

  it("does not wait for the publication of a run that a later one keeps out", async () => {
    runs = [
      listed({
        id: NEW,
        as_of: "2026-12-07",
        published_at: null,
        finished_at: "2026-12-24T11:59:00Z",
      }),
      listed({}),
    ];
    open("/forecast-runs");
    await screen.findByRole("table");
    expect(screen.getByText(ptBR["forecast.state.unpublished"])).toBeInTheDocument();
    await pass(OFTEN_MS * 2);
    expect(reads(NEW)).toBe(0);
  });

  it("tells the published run from those it replaced", async () => {
    runs = [listed({}), listed({ id: NEW, as_of: "2026-12-07" })];
    open("/forecast-runs");
    await screen.findByRole("table");
    expect(within(rowOf(review.id) as HTMLElement).getByText("Publicada")).toBeVisible();
    expect(within(rowOf(NEW) as HTMLElement).getByText("Substituída")).toBeVisible();
  });

  it("says the same on a run's page as in the list", async () => {
    runs = [
      listed({}),
      { ...started, as_of: "2026-12-07", status: "completed", finished_at: "2026-12-24T11:59:00Z" },
    ];
    open(`/forecast-runs/${NEW}`);
    expect(await screen.findByText(ptBR["forecast.state.unpublished"])).toBeInTheDocument();
    const before = reads(NEW);
    await pass(OFTEN_MS * 2);
    expect(reads(NEW)).toBe(before);
  });

  it.each([
    ["history_too_short", "Envie dados que cubram", false],
    ["too_many_series", "Use dados com menos séries", false],
    ["run_timed_out", "Inicie outra", true],
    ["run_lost", "Inicie outra", true],
  ] as const)("says why a run failed, and what to do: %s", async (code, todo, forSupport) => {
    runs = [{ ...started, status: "failed", error_code: code }];
    open(`/forecast-runs?started=${NEW}`);
    const reason = ptBR[`forecast.reason.${code}`];
    await waitFor(() => {
      expect(screen.getAllByRole("status").map((line) => line.textContent)).toContainEqual(
        expect.stringContaining(reason),
      );
    });
    expect(rowOf(NEW)).toHaveTextContent(reason);
    fireEvent.click(within(rowOf(NEW) as HTMLElement).getByRole("link"));
    const alert = await screen.findByRole("alert");
    expect(alert).toHaveTextContent(reason);
    expect(alert).toHaveTextContent(todo);
    expect(alert.textContent.includes(NEW)).toBe(forSupport);
    expect(await axeViolations()).toEqual([]);
  });

  it.each([null, "a_code_of_a_later_version"])("shows a general failure for %j", async (code) => {
    runs = [{ ...started, status: "failed", error_code: code }];
    open(`/forecast-runs/${NEW}`);
    const alert = await screen.findByRole("alert");
    expect(alert).toHaveTextContent(ptBR["forecast.failed"]);
    expect(alert).toHaveTextContent(NEW);
    expect(document.body).not.toHaveTextContent("a_code_of");
  });

  it("ignores an address that names no run", async () => {
    open("/forecast-runs?started=whatever");
    expect(await screen.findByText(ptBR["review.runs.empty"])).toBeInTheDocument();
    expect(screen.queryByText(ptBR["forecast.asked"])).not.toBeInTheDocument();
  });

  it("updates a run's own page, and says what to do when it fails", async () => {
    runs = [started];
    open(`/forecast-runs/${NEW}`);
    expect(await screen.findByText(ptBR["forecast.state.running"])).toBeInTheDocument();
    runs = [{ ...started, status: "failed", error_code: "run_inputs_changed" }];
    await pass(OFTEN_MS);
    // A reason that only support can use: the general text, with the id to give them and not the code.
    const alert = await screen.findByRole("alert");
    expect(alert).toHaveTextContent(NEW);
    expect(alert).not.toHaveTextContent("run_inputs_changed");
    expect(screen.getByText(ptBR["forecast.state.failed"])).toBeInTheDocument();
  });

  describe("cancelling", () => {
    const offer = () => screen.findByRole("button", { name: ptBR["forecast.cancel"] });
    const noOffer = () => {
      expect(
        screen.queryByRole("button", { name: ptBR["forecast.cancel"] }),
      ).not.toBeInTheDocument();
    };
    const choose = async (choice: "forecast.cancel" | "forecast.cancel.keep") => {
      const dialog = await screen.findByRole("dialog", { name: ptBR["forecast.cancel.ask"] });
      fireEvent.click(within(dialog).getByRole("button", { name: ptBR[choice] }));
    };

    it("asks first, and shows on the run's page when it stopped", async () => {
      runs = [started];
      open(`/forecast-runs/${NEW}`);
      const button = await offer();
      fireEvent.click(button);
      await screen.findByRole("dialog");
      await waitFor(() => {
        expect(screen.getByRole("button", { name: ptBR["forecast.cancel.keep"] })).toHaveFocus();
      });
      expect(await axeViolations()).toEqual([]);
      await choose("forecast.cancel.keep");
      await waitFor(() => {
        expect(button).toHaveFocus();
      });
      expect(cancelled).toEqual([]);

      fireEvent.click(button);
      await choose("forecast.cancel");
      const asked = await screen.findByText(ptBR["forecast.cancel.asked"]);
      await waitFor(() => {
        expect(asked).toHaveFocus();
      });
      expect(cancelled).toEqual([NEW]);
      noOffer();

      runs = [{ ...started, status: "cancelled" }];
      await pass(OFTEN_MS);
      expect(await screen.findByText(ptBR["forecast.cancel.done"])).toBeInTheDocument();
      expect(screen.getByText(ptBR["forecast.state.cancelled"])).toBeInTheDocument();
      expect(await axeViolations()).toEqual([]);
    });

    it("reads a run often again once it was asked to stop", async () => {
      runs = [started];
      open(`/forecast-runs/${NEW}`);
      await offer();
      await pass(6 * 60_000);
      fireEvent.click(await offer());
      await choose("forecast.cancel");
      await screen.findByText(ptBR["forecast.cancel.asked"]);
      runs = [{ ...started, status: "cancelled" }];
      await pass(OFTEN_MS);
      expect(await screen.findByText(ptBR["forecast.cancel.done"])).toBeInTheDocument();
    });

    it("says when the run completed before it could stop", async () => {
      runs = [started];
      open(`/forecast-runs/${NEW}`);
      fireEvent.click(await offer());
      runs = [{ ...started, status: "completed", finished_at: "2026-12-24T12:00:20Z" }];
      await choose("forecast.cancel");
      await pass(OFTEN_MS);
      expect(await screen.findByText(ptBR["forecast.cancel.completed"])).toBeInTheDocument();
    });

    it("keeps the focus on the page when the run failed while the dialog asked", async () => {
      runs = [started];
      open(`/forecast-runs/${NEW}`);
      fireEvent.click(await offer());
      await screen.findByRole("dialog");
      runs = [{ ...started, status: "failed", error_code: "run_failed" }];
      await pass(OFTEN_MS);
      await screen.findByText(ptBR["forecast.state.failed"]);
      await choose("forecast.cancel.keep");
      await waitFor(() => {
        expect(document.querySelector("main")).toHaveFocus();
      });
    });

    it("cancels a run just started that no worker has taken yet", async () => {
      open(`/forecast-runs?started=${NEW}`);
      await screen.findByText(ptBR["forecast.asked"]);
      fireEvent.click(await offer());
      await choose("forecast.cancel");
      expect(await screen.findByText(ptBR["forecast.cancel.askedBeforeStart"])).toBeInTheDocument();
      expect(cancelled).toEqual([NEW]);
      await pass(LATE_MS);
      expect(screen.queryByText(ptBR["forecast.askedLongAgo"])).not.toBeInTheDocument();
      noOffer();
    });

    it("says when nothing was cancelled, and lets a failure be tried again", async () => {
      runs = [started];
      refusals = ["workflows_unavailable", "run_not_running"];
      open(`/forecast-runs?started=${NEW}`);
      await screen.findByText(/está em andamento/);
      fireEvent.click(await offer());
      await choose("forecast.cancel");
      expect(await screen.findByRole("alert")).toHaveTextContent(
        ptBR["forecast.cancel.unavailable"],
      );
      await choose("forecast.cancel");
      expect(await screen.findByText(ptBR["forecast.cancel.ended"])).toBeInTheDocument();
      expect(cancelled).toEqual([]);
    });

    it.each([`/forecast-runs/${NEW}`, `/forecast-runs?started=${NEW}`])(
      "is only for who may start a run: %s",
      async (path) => {
        runs = [started];
        open(path, meFixture({ roles: ["viewer"], permissions: ["data.read"] }));
        await screen.findAllByText(ptBR["forecast.state.running"]);
        noOffer();
      },
    );

    it("is not offered on a run that ended", async () => {
      runs = [listed({})];
      open(`/forecast-runs/${review.id}`);
      await screen.findByText(ptBR["forecast.state.published"]);
      noOffer();
    });
  });
});
