/** The screens of the policy simulations: the list, the form, the wait and the comparison. */
import { act, configure, fireEvent, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { Session } from "@horizon/web-kit/session";
import { fakeProvider } from "@horizon/web-kit/testing";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import {
  failedWith,
  FakeSimulations,
  groupOf,
  OLD_RUN,
  PAGE,
  refusal,
  RUN,
  RUNNING,
  runOf,
  simulation,
  VIEWER,
} from "../features/inventory/simulationFixtures";
import { GIVE_UP_MS, OFTEN_FOR_MS, OFTEN_MS, SELDOM_MS } from "../features/inventory/useSimulation";
import { LOCALE_STORAGE_KEY } from "../i18n/locales";
import { openApp } from "../test/app";
import { en, ptBR } from "../test/intl";

configure({ asyncUtilTimeout: 5000 }); // the PC may be busy
const LONG = { timeout: 30_000 };

let session: Session;
let shop: FakeSimulations;

const LIST = "/inventory/simulations";
const NEW = `${LIST}/new`;
const ONE = `${LIST}/${simulation().id}`;

function open(path: string, me?: typeof VIEWER) {
  fakeProvider().api = shop.answer(me);
  return openApp(path, session);
}

const field = (label: string, at = 0) => screen.getAllByLabelText(label)[at] as HTMLInputElement;
const fill = (label: string, value: string, at = 0) =>
  fireEvent.change(field(label, at), { target: { value } });
const press = (name: string) => {
  fireEvent.click(screen.getByRole("button", { name }));
};
const LEAD = ptBR["simulations.policy.lead_time_days"];
const NAME = ptBR["simulations.policy.name"];
const ASK = ptBR["simulations.ask"];
const level = (segment: string) => `Segmento ${segment} (%)`;
const formReady = () => screen.findByRole("button", { name: ASK });

beforeEach(() => {
  localStorage.setItem(LOCALE_STORAGE_KEY, "pt-BR");
  session = new Session();
  shop = new FakeSimulations();
});

afterEach(() => {
  vi.useRealTimers();
  session.close();
  localStorage.clear();
  vi.restoreAllMocks();
});

describe("asking for a simulation", LONG, () => {
  it("asks for a simulation of a completed run, with three policies and a narrower scope", async () => {
    const router = open(NEW);
    await formReady();
    fireEvent.click(screen.getByRole("checkbox", { name: "CZ" }));
    fireEvent.click(screen.getByRole("checkbox", { name: "AX" }));
    fill(ptBR["simulations.location"], " L1 ");
    fill(ptBR["inventory.item"], "P1");
    fill(NAME, "rápida");
    fill(LEAD, "3");
    press("Adicionar política");
    fill(NAME, "segura", 1);
    fill(level("AX"), "99,9", 1);
    press("Adicionar política");
    fill(NAME, "diária", 2);
    fill(ptBR["simulations.policy.review_days"], "0", 2);
    press("Já são 3 políticas, o máximo");
    expect(screen.getAllByLabelText(NAME)).toHaveLength(3);
    press(ASK);

    await screen.findByText(ptBR["simulations.told.running"]);
    expect(router.state.location.pathname).toBe(`${LIST}/${shop.rows[0]?.id ?? ""}`);
    expect(shop.asked.map(({ body }) => body)).toEqual([
      {
        run_id: RUN,
        scope: { segments: ["AX", "CZ"], location_code: "L1", item_code: "P1" },
        policies: [
          { name: "rápida", lead_time_days: 3 },
          { name: "segura", service_levels: { AX: 0.999 } },
          { name: "diária", review_days: 0 },
        ],
      },
    ]);
  });

  it("opens with the run of the address", async () => {
    shop.older = [runOf({ id: OLD_RUN, scope: "south" })];
    open(`${NEW}?run=${OLD_RUN}`);
    await formReady();
    expect(field(ptBR["simulations.run"])).toHaveValue(OLD_RUN);
    expect(field(ptBR["simulations.run"])).toHaveTextContent("south, a partir de 28/12/2026");
  });

  it("asks for another run when that of the address is gone", async () => {
    open(`${NEW}?run=${OLD_RUN}`);
    await formReady();
    expect(screen.getByText(ptBR["simulations.runGone"])).toBeInTheDocument();
    fill(NAME, "rápida");
    fill(LEAD, "3");
    press(ASK);
    expect(await screen.findByText(ptBR["simulations.problem.runMissing"])).toBeInTheDocument();
    expect(shop.asked).toEqual([]);
  });

  it("refuses a policy that changes nothing, and names that cannot be told apart", async () => {
    open(NEW);
    await formReady();
    press("Adicionar política");
    fill(NAME, "Atual");
    fill(level("AX"), "100");
    press(ASK);
    expect(await screen.findByText(ptBR["simulations.problem.nameCurrent"])).toBeInTheDocument();
    expect(screen.getByText(ptBR["simulations.problem.level"])).toBeInTheDocument();
    expect(screen.getByText(ptBR["simulations.problem.nameMissing"])).toBeInTheDocument();
    expect(screen.getByText(ptBR["simulations.problem.nothing"])).toBeInTheDocument();
    fill(NAME, "a");
    fill(NAME, "a", 1);
    fill(LEAD, "3651");
    fill(NAME, "a".repeat(61));
    press(ASK);
    expect(await screen.findByText(ptBR["simulations.problem.nameLong"])).toBeInTheDocument();
    fill(NAME, "a");
    press(ASK);
    expect(await screen.findByText(ptBR["simulations.problem.nameTaken"])).toBeInTheDocument();
    expect(screen.getByText(ptBR["simulations.problem.days"])).toBeInTheDocument();
    expect(shop.asked).toEqual([]);
  });

  it("does not send a level of a segment that left the scope", async () => {
    open(NEW);
    await formReady();
    fill(NAME, "rápida");
    fill(level("AX"), "99");
    fill(LEAD, "3");
    fireEvent.click(screen.getByRole("checkbox", { name: "CZ" }));
    expect(screen.queryByLabelText(level("AX"))).not.toBeInTheDocument();
    press(ASK);
    await waitFor(() => {
      expect(shop.asked).toHaveLength(1);
    });
    expect(shop.asked[0]?.body.policies).toEqual([{ name: "rápida", lead_time_days: 3 }]);
  });

  it("reads percentages and days as the language writes them", async () => {
    localStorage.setItem(LOCALE_STORAGE_KEY, "en");
    open(NEW);
    await screen.findByRole("button", { name: en["simulations.ask"] });
    fill(en["simulations.policy.name"], "faster");
    fill(en["simulations.policy.lead_time_days"], "2.5");
    fill("Segment AX (%)", "97.5");
    press(en["simulations.ask"]);
    await waitFor(() => {
      expect(shop.asked).toHaveLength(1);
    });
    expect(shop.asked[0]?.body.policies).toEqual([
      { name: "faster", lead_time_days: 2.5, service_levels: { AX: 0.975 } },
    ]);
  });

  it("sends the same key again after a lost answer", async () => {
    open(NEW);
    await formReady();
    fill(NAME, "rápida");
    fill(LEAD, "3");
    shop.next = "lost";
    press(ASK);
    expect(await screen.findByRole("alert")).toHaveTextContent(
      ptBR["simulations.error.unreachable"],
    );
    press(ASK);
    await screen.findByText(ptBR["simulations.told.running"]);
    expect(shop.asked[1]?.key).toBe(shop.asked[0]?.key);
    expect(shop.rows).toHaveLength(1);
  });

  it("sends another key once the form says something else", async () => {
    open(NEW);
    await formReady();
    fill(NAME, "rápida");
    fill(LEAD, "3");
    shop.next = refusal(503, "workflows_unavailable");
    press(ASK);
    await screen.findByRole("alert");
    fill(LEAD, "4");
    press(ASK);
    await screen.findByText(ptBR["simulations.told.running"]);
    expect(shop.asked[1]?.key).not.toBe(shop.asked[0]?.key);
  });

  it("does not give a new policy the errors of one that was removed", async () => {
    open(NEW);
    await formReady();
    press("Adicionar política");
    press(ASK);
    expect(await screen.findAllByText(ptBR["simulations.problem.nameMissing"])).toHaveLength(2);
    press("Remover a política 2");
    press("Adicionar política");
    expect(screen.getAllByText(ptBR["simulations.problem.nameMissing"])).toHaveLength(1);
    expect(field(NAME, 1)).toBeValid();
  });

  it("leads to the one that runs when another is asked for", async () => {
    shop.rows = [simulation(RUNNING)];
    open(NEW);
    await formReady();
    fill(NAME, "rápida");
    fill(LEAD, "3");
    press(ASK);
    const alert = await screen.findByRole("alert");
    expect(alert).toHaveTextContent(ptBR["simulations.error.simulation_running"]);
    expect(
      within(alert).getByRole("link", { name: ptBR["simulations.toRunning"] }),
    ).toHaveAttribute("href", LIST);
    expect(field(NAME)).toHaveValue("rápida"); // the form keeps everything
  });

  it.each([
    [404, "run_not_found"],
    [409, "run_not_completed"],
    [403, "outside_data_scope"],
    [429, "rate_limited"],
    [503, "workflows_unavailable"],
  ] as const)("says why it was refused: %i %s", async (status, code) => {
    shop.next = refusal(status, code);
    open(NEW);
    await formReady();
    fill(NAME, "rápida");
    fill(LEAD, "3");
    press(ASK);
    expect(await screen.findByRole("alert")).toHaveTextContent(ptBR[`simulations.error.${code}`]);
  });

  it("fills the form in from one that was too large", async () => {
    shop.rows = [failedWith("simulation_too_large")];
    open(ONE);
    fireEvent.click(await screen.findByRole("link", { name: ptBR["simulations.again"] }));
    await formReady();
    expect(field(NAME)).toHaveValue("fornecedor rápido");
    expect(field(LEAD)).toHaveValue("3");
    expect(field(level("AX"))).toHaveValue("99,9");
    expect(field(ptBR["simulations.location"])).toHaveValue("L1");
    expect(screen.getByRole("checkbox", { name: "CZ" })).toBeChecked();
    fill(ptBR["inventory.item"], "P1");
    press(ASK);
    await waitFor(() => {
      expect(shop.asked).toHaveLength(1);
    });
    expect(shop.asked[0]?.body).toEqual({
      run_id: RUN,
      scope: { segments: ["AX", "CZ"], location_code: "L1", item_code: "P1" },
      policies: [{ name: "fornecedor rápido", lead_time_days: 3, service_levels: { AX: 0.999 } }],
    });
  });

  it("is only for whoever manages the policies", async () => {
    shop.rows = [simulation()];
    open(LIST, VIEWER);
    await screen.findByRole("table");
    expect(screen.queryByRole("link", { name: ptBR["simulations.new"] })).not.toBeInTheDocument();
  });

  it("is reached from the review of a completed run", async () => {
    open(`/forecast-runs/${RUN}`);
    expect(await screen.findByRole("link", { name: ptBR["simulations.ofRun"] })).toHaveAttribute(
      "href",
      `${NEW}?run=${RUN}`,
    );
  });
});

describe("while it runs, and when it fails", LONG, () => {
  it("shows it running, then its result without a reload", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    shop.rows = [simulation(RUNNING)];
    open(ONE);
    await screen.findByText(ptBR["simulations.told.running"]);
    shop.end(simulation().id, simulation());
    await act(() => vi.advanceTimersByTimeAsync(OFTEN_MS));
    expect(await screen.findByText(ptBR["simulations.told.completed"])).toBeInTheDocument();
    expect(screen.getByRole("table", { name: ptBR["simulations.all.caption"] })).toBeVisible();
    const { reads } = shop;
    await act(() => vi.advanceTimersByTimeAsync(10 * SELDOM_MS));
    expect(shop.reads).toBe(reads); // it has ended
  });

  it("reads nothing while the page is hidden, and stops after hours", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    shop.rows = [simulation(RUNNING)];
    open(ONE);
    await screen.findByText(ptBR["simulations.told.running"]);
    const hidden = vi.spyOn(document, "hidden", "get").mockReturnValue(true);
    const { reads } = shop;
    await act(() => vi.advanceTimersByTimeAsync(GIVE_UP_MS));
    expect(shop.reads).toBe(reads);
    hidden.mockReturnValue(false);
    act(() => {
      document.dispatchEvent(new Event("visibilitychange")); // read at once
    });
    const late = await screen.findByText(ptBR["simulations.late"]);
    expect(late.closest("[role=status]")).toBeInTheDocument();
    shop.end(simulation().id, simulation());
    press(ptBR["data.upload.refresh"]);
    expect(screen.getByRole("heading", { level: 1 })).toHaveFocus(); // the button goes
    expect(await screen.findByText(ptBR["simulations.told.completed"])).toBeInTheDocument();
  });

  it("reads one that is opened in a hidden page once", async () => {
    vi.spyOn(document, "hidden", "get").mockReturnValue(true);
    shop.rows = [simulation(RUNNING)];
    open(ONE);
    expect(await screen.findByText(ptBR["simulations.told.running"])).toBeInTheDocument();
    expect(shop.reads).toBe(1);
  });

  it("reads often at first, then less", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    shop.rows = [simulation(RUNNING)];
    open(ONE);
    await screen.findByText(ptBR["simulations.told.running"]);
    const during = async (time: number) => {
      const before = shop.reads;
      await act(() => vi.advanceTimersByTimeAsync(time));
      return shop.reads - before;
    };
    const often = await during(12 * OFTEN_MS);
    expect(often).toBeGreaterThanOrEqual(11);
    await during(OFTEN_FOR_MS);
    expect(await during(4 * SELDOM_MS)).toBeLessThanOrEqual(5);
  });

  it("goes on after a read that failed", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    shop.rows = [simulation(RUNNING)];
    open(ONE);
    await screen.findByText(ptBR["simulations.told.running"]);
    const provider = fakeProvider();
    provider.api = () => refusal(503, "serving_busy");
    await act(() => vi.advanceTimersByTimeAsync(OFTEN_MS));
    expect(await screen.findByRole("alert")).toBeInTheDocument();
    shop.end(simulation().id, simulation());
    provider.api = shop.answer();
    await act(() => vi.advanceTimersByTimeAsync(OFTEN_MS));
    expect(await screen.findByText(ptBR["simulations.told.completed"])).toBeInTheDocument();
    expect(screen.queryByRole("alert")).not.toBeInTheDocument();
  });

  it.each([
    ["simulation_too_large", "simulation_too_large"],
    ["run_without_inventory_policies", "run_without_inventory_policies"],
    ["run_not_found", "run_not_found"],
    ["simulation_failed", "simulation_failed"],
    ["a_newer_code", "simulation_failed"],
  ] as const)("says why it failed: %s", async (code, words) => {
    shop.rows = [failedWith(code)];
    open(ONE);
    expect(await screen.findByText(ptBR[`simulations.failed.${words}`])).toBeInTheDocument();
    expect(screen.queryByRole("table")).not.toBeInTheDocument();
  });

  it("says that a simulation does not exist", async () => {
    open(ONE);
    expect(await screen.findByRole("alert")).toHaveTextContent(
      ptBR["simulations.error.simulation_not_found"],
    );
  });
});

const cellsOf = (table: HTMLElement) =>
  within(table)
    .getAllByRole("row")
    .map((row) => [...row.querySelectorAll("th, td")].map((cell) => cell.textContent));

describe("the comparison", LONG, () => {
  const shown = async (change = {}) => {
    shop.rows = [simulation(change)];
    open(ONE);
    await screen.findByText(ptBR["simulations.told.completed"]);
  };

  it("shows each measure of each policy next to the current one", async () => {
    await shown();
    const table = screen.getByRole("table", { name: ptBR["simulations.all.caption"] });
    expect(cellsOf(table)).toEqual([
      ["Medida", "Atual", "fornecedor rápido"],
      [
        "Nível de serviço",
        "94,1%",
        "96,2%, 2,1 pontos percentuais acima da política atual+2,1 p.p.",
      ],
      ["Nível de atendimento (fill rate)", "97,0%", "97,0%, igual à atualigual à atual"],
      [
        "Valor médio do estoque",
        "12.000,50",
        "10.500,25, 1.500,25 abaixo da política atual-1.500,25",
      ],
      ["Pedidos", "400", "401, 1 acima da política atual+1"],
      ["Dias em falta", "90", "60, 30 abaixo da política atual-30"],
    ]);
  });

  it("shows each segment, and why a value is missing", async () => {
    await shown();
    const table = screen.getByRole("table", { name: "Nível de serviço, por segmento" });
    expect(cellsOf(table).map(([name]) => name)).toEqual(["Segmento", "AX", "CZ"]);
    expect(cellsOf(table)[2]).toEqual([
      "CZ",
      "Sem recebimentos no período",
      "Sem recebimentos no período",
    ]);
    const value = screen.getByRole("table", { name: "Valor médio do estoque, por segmento" });
    expect(cellsOf(value)[2]?.[1]).toBe("Sem custo unitário");
    expect(screen.getAllByRole("table", { name: /, por segmento$/ })).toHaveLength(5);
  });

  it("does not repeat the table when all is of one segment", async () => {
    await shown({ results: [groupOf(), groupOf({ segment: "AX" })] });
    expect(screen.getByText(/^Todos os itens comparados são do segmento AX/)).toBeInTheDocument();
    expect(screen.queryByRole("table", { name: /, por segmento$/ })).not.toBeInTheDocument();
  });

  it("says what was left out and why", async () => {
    await shown();
    const table = screen.getByRole("table", { name: ptBR["simulations.leftOut"] });
    expect(cellsOf(table)).toEqual([
      ["Motivo", "Itens por local"],
      ["Sem prazo de entrega", "7"],
      ["Histórico curto demais", "2"],
      ["Outro motivo", "3"],
    ]);
  });

  it("says what has no cost", async () => {
    await shown();
    const table = screen.getByRole("table", { name: ptBR["simulations.compared"] });
    expect(cellsOf(table).slice(1)).toEqual([
      ["Total", "120", "3"],
      ["AX", "117", "0"],
      ["CZ", "3", "3"],
    ]);
    expect(screen.getByText(ptBR["simulations.unpricedAbout"])).toBeInTheDocument();
  });

  it("says that the numbers do not promise a service level", async () => {
    await shown();
    expect(screen.getByText(ptBR["simulations.noPromise"])).toBeVisible();
  });

  it("says that nothing fits the scope", async () => {
    await shown({ results: [groupOf({ item_locations: 0, unpriced: 0 })], skipped: {} });
    expect(screen.getByText(ptBR["simulations.nothingFits"])).toBeInTheDocument();
    expect(screen.queryByRole("table")).not.toBeInTheDocument();
  });

  it("says that all was left out", async () => {
    await shown({
      results: [groupOf({ item_locations: 0, unpriced: 0 })],
      skipped: { no_demand: 4 },
    });
    expect(screen.getByText(ptBR["simulations.allLeftOut"])).toBeInTheDocument();
    expect(screen.getAllByRole("table")).toHaveLength(1);
  });

  it("says what was asked for", async () => {
    await shown();
    expect(screen.getByText("segmentos AX e CZ · local L1")).toBeInTheDocument();
    expect(
      screen.getByText("prazo de entrega: 3 dias; nível de serviço: AX 99,9%"),
    ).toBeInTheDocument();
    expect(
      await screen.findByRole("link", { name: "default, a partir de 28/12/2026" }),
    ).toHaveAttribute("href", `/forecast-runs/${RUN}`);
  });
});

describe("earlier simulations", LONG, () => {
  it("lists earlier simulations and opens one", async () => {
    const more = Array.from({ length: PAGE }, (_, at) =>
      simulation({ id: `0197f2f4-0000-7000-8000-${String(at).padStart(12, "0")}` }),
    );
    shop.rows = [simulation({ created_by: "user-1" }), ...more];
    const router = open(LIST);
    await waitFor(() => {
      expect(screen.getAllByRole("rowheader")).toHaveLength(PAGE);
    });
    const [, first] = screen.getAllByRole("row");
    expect(first).toHaveTextContent(
      /você.*fornecedor rápido.*segmentos AX e CZ · local L1.*Concluída/,
    );
    press(ptBR["common.more"]);
    await waitFor(() => {
      expect(screen.getAllByRole("rowheader")).toHaveLength(PAGE + 1);
    });
    fireEvent.click(within(first as HTMLElement).getByRole("link"));
    await screen.findByText(ptBR["simulations.told.completed"]);
    expect(router.state.location.pathname).toBe(ONE);
  });

  it("follows the one that runs", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    shop.rows = [simulation(RUNNING), simulation({ id: OLD_RUN })];
    open(LIST);
    await screen.findByText(ptBR["simulations.status.running"]);
    shop.end(simulation().id, failedWith("simulation_too_large"));
    await act(() => vi.advanceTimersByTimeAsync(OFTEN_MS));
    expect(
      await screen.findByText(ptBR["simulations.failed.simulation_too_large"]),
    ).toBeInTheDocument();
  });

  it("offers to read the one that runs again after hours", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    shop.rows = [simulation(RUNNING)];
    open(LIST);
    await screen.findByText(ptBR["simulations.status.running"]);
    const hidden = vi.spyOn(document, "hidden", "get").mockReturnValue(true);
    await act(() => vi.advanceTimersByTimeAsync(GIVE_UP_MS));
    hidden.mockReturnValue(false);
    act(() => {
      document.dispatchEvent(new Event("visibilitychange"));
    });
    expect(await screen.findByText(ptBR["simulations.late"])).toBeInTheDocument();
    shop.end(simulation().id, simulation());
    press(ptBR["data.upload.refresh"]);
    expect(await screen.findByText(ptBR["simulations.status.completed"])).toBeInTheDocument();
  });

  it("says that there are none", async () => {
    open(LIST);
    expect(await screen.findByText(ptBR["simulations.none"])).toBeInTheDocument();
  });

  it("opens one whose run was deleted", async () => {
    shop.runs = [];
    shop.rows = [simulation()];
    open(ONE);
    expect(await screen.findByText(ptBR["simulations.runDeleted"])).toBeInTheDocument();
    expect(screen.getByRole("table", { name: ptBR["simulations.all.caption"] })).toBeVisible();
  });

  it("is reached from the stock page", async () => {
    const user = userEvent.setup();
    const router = open("/inventory");
    await user.click(await screen.findByRole("link", { name: ptBR["simulations.title"] }));
    expect(router.state.location.pathname).toBe(LIST);
  });
});
