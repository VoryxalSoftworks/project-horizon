/** The policy simulations with the keyboard alone, and what a screen reader is told. */
import { act, configure, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { Session } from "@horizon/web-kit/session";
import { axeViolations, fakeProvider } from "@horizon/web-kit/testing";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import {
  failedWith,
  FakeSimulations,
  RUNNING,
  simulation,
} from "../features/inventory/simulationFixtures";
import { OFTEN_MS } from "../features/inventory/useSimulation";
import { LOCALE_STORAGE_KEY } from "../i18n/locales";
import { openApp } from "../test/app";
import { ptBR } from "../test/intl";

configure({ asyncUtilTimeout: 5000 }); // the PC may be busy
const LONG = { timeout: 30_000 };
const LIST = "/inventory/simulations";
const ONE = `${LIST}/${simulation().id}`;
const NAME = ptBR["simulations.policy.name"];
const LEAD = ptBR["simulations.policy.lead_time_days"];

let session: Session;
let shop: FakeSimulations;

function open(path: string) {
  fakeProvider().api = shop.answer();
  openApp(path, session);
}

/** The name of a control as a screen reader says it, for the kinds that these pages have. */
function nameOf(element: Element | null): string {
  const label = element instanceof HTMLInputElement ? element.labels?.[0]?.textContent : undefined;
  return label ?? element?.getAttribute("aria-label") ?? element?.textContent ?? "";
}

type User = ReturnType<typeof userEvent.setup>;

/** Tab until the focus is on the control of this name; it fails when there is none in reach. */
async function tabTo(user: User, name: string) {
  for (let stop = 0; stop < 80; stop += 1) {
    await user.tab();
    if (nameOf(document.activeElement) === name) return;
  }
  throw new Error(`the Tab key does not reach "${name}"`);
}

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

describe("the policy simulations without a mouse or a screen", LONG, () => {
  it("goes from the list to a result with the keyboard alone", async () => {
    const user = userEvent.setup();
    open(LIST);
    await screen.findByText(ptBR["simulations.none"]);
    await tabTo(user, ptBR["simulations.new"]);
    await user.keyboard("{Enter}");
    await screen.findByRole("button", { name: ptBR["simulations.ask"] });
    await tabTo(user, "AX");
    await user.keyboard(" ");
    await tabTo(user, NAME);
    await user.keyboard("rápida");
    await tabTo(user, LEAD);
    await user.keyboard("3{Enter}");
    await screen.findByText(ptBR["simulations.told.running"]);
    expect(shop.asked[0]?.body).toMatchObject({
      scope: { segments: ["AX"] },
      policies: [{ name: "rápida", lead_time_days: 3 }],
    });
    shop.end(shop.rows[0]?.id ?? "", simulation({ id: shop.rows[0]?.id }));
    await screen.findByText(ptBR["simulations.told.completed"], {}, { timeout: 2 * OFTEN_MS });
    await tabTo(user, ptBR["simulations.all.caption"]); // a wide table scrolls by keyboard
    expect(document.activeElement).toHaveAttribute("role", "region");
  });

  it("puts the focus on the first field that is wrong, and says why with it", async () => {
    const user = userEvent.setup();
    open(`${LIST}/new`);
    await user.click(await screen.findByRole("button", { name: ptBR["simulations.ask"] }));
    const name = screen.getByLabelText(NAME);
    expect(name).toHaveFocus();
    expect(name).toBeInvalid();
    expect(name).toHaveAccessibleDescription(
      new RegExp(ptBR["simulations.problem.nameMissing"].replace(".", "\\.")),
    );
    await user.keyboard("rápida{Enter}");
    expect(screen.getByLabelText(LEAD)).toHaveFocus();
    expect(screen.getByLabelText(LEAD)).toHaveAccessibleDescription(
      ptBR["simulations.problem.nothing"],
    );
  });

  it("keeps the place when a policy is added or removed", async () => {
    const user = userEvent.setup();
    open(`${LIST}/new`);
    const add = await screen.findByRole("button", { name: "Adicionar política" });
    add.focus();
    await user.keyboard("{Enter}");
    const second = screen.getByRole("group", { name: "Política 2" });
    expect(within(second).getByLabelText(NAME)).toHaveFocus();
    await user.click(screen.getByRole("button", { name: "Remover a política 1" }));
    expect(add).toHaveFocus();
    expect(screen.getAllByRole("group", { name: /^Política \d$/ })).toHaveLength(1);
  });

  it("gives each cell the headers of its policy and its measure", async () => {
    shop.rows = [simulation()];
    open(ONE);
    const table = await screen.findByRole("table", { name: ptBR["simulations.all.caption"] });
    expect(within(table).getAllByRole("columnheader").map(nameOf)).toEqual([
      "Medida",
      "Atual",
      "fornecedor rápido",
    ]);
    expect(within(table).getAllByRole("rowheader")).toHaveLength(5);
    expect(
      within(table).getByRole("cell", {
        name: "96,2%, 2,1 pontos percentuais acima da política atual", // once: the short form is only seen
      }),
    ).toBeInTheDocument();
  });

  it("announces the end once, and leaves the focus where it is", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    shop.rows = [simulation(RUNNING)];
    open(ONE);
    await screen.findByText(ptBR["simulations.told.running"]);
    const region = screen.getByRole("status");
    const back = screen.getByRole("link", { name: ptBR["simulations.toList"] });
    back.focus();
    let changes = 0;
    const observer = new MutationObserver(() => {
      changes += 1;
    });
    observer.observe(region, { subtree: true, childList: true, characterData: true });
    await act(() => vi.advanceTimersByTimeAsync(2 * OFTEN_MS)); // still running: nothing to say
    expect(changes).toBe(0);
    shop.end(simulation().id, simulation());
    await act(() => vi.advanceTimersByTimeAsync(OFTEN_MS));
    await waitFor(() => {
      expect(region).toHaveTextContent(ptBR["simulations.told.completed"]);
    });
    expect(changes).toBe(1);
    expect(back).toHaveFocus();
    observer.disconnect();
  });

  it("has no axe violations", async () => {
    const user = userEvent.setup();
    shop.rows = [simulation(RUNNING), { ...failedWith("run_not_found"), id: "f" }];
    open(LIST);
    await screen.findByRole("table", { name: ptBR["simulations.title"] });
    expect(await axeViolations()).toEqual([]);
    await user.click(screen.getByRole("link", { name: ptBR["simulations.new"] }));
    await user.click(await screen.findByRole("button", { name: "Adicionar política" }));
    await user.click(screen.getByRole("button", { name: ptBR["simulations.ask"] }));
    expect(await axeViolations()).toEqual([]);
  });

  it.each([
    ["running", simulation(RUNNING)],
    ["failed", failedWith("simulation_too_large")],
    ["completed", simulation()],
  ] as const)("has no axe violations while it is %s", async (status, one) => {
    shop.rows = [one];
    open(ONE);
    await screen.findByText(ptBR[`simulations.told.${status}`]);
    expect(await axeViolations()).toEqual([]);
  });
});
