import { screen, within } from "@testing-library/react";
import { axeViolations } from "@horizon/web-kit/testing";
import { afterEach, beforeEach, describe, expect, it } from "vitest";

import { ACME, FakeService, openConsole, ptBR } from "../../test/console";

beforeEach(() => {
  localStorage.setItem("horizon.locale", "pt-BR");
});

afterEach(() => {
  localStorage.clear();
  sessionStorage.clear();
});

const plain = (text: string | null | undefined) => (text ?? "").replace(/[\u00a0\u202f]/g, " ");
const cells = async (measure: string) => {
  const row = (await screen.findByRole("rowheader", { name: measure })).closest("tr");
  return [...(row?.querySelectorAll("td") ?? [])].map((cell) => plain(cell.textContent));
};

describe("a tenant's page", () => {
  it("shows its plan, its limits and whose they are", async () => {
    const service = new FakeService();
    service.frozenYears = 7;
    await openConsole(`/tenants/${ACME}`, service);

    expect(await screen.findByRole("heading", { name: "Acme Foods" })).toBeInTheDocument();
    const plan = screen.getByRole("region", { name: ptBR["plan.title"] });
    const facts = [...plan.querySelectorAll("dl > div")].map((one) => [
      one.querySelector("dt")?.textContent,
      one.querySelector("dd")?.textContent,
    ]);
    expect(facts).toEqual([
      [ptBR["plan.name"], "Profissional"],
      [ptBR["plan.since"], "06/11/2026"],
      [ptBR["change.field.active_series"], "50.000 (do plano)"],
      [ptBR["change.field.planner_seats"], "12 (próprio do cliente)"],
      [ptBR["plan.frozenYears"], "7 anos"],
    ]);
    expect(await axeViolations()).toEqual([]);
  });

  it("shows this month's usage against the limits", async () => {
    await openConsole(`/tenants/${ACME}`);

    expect(await cells(ptBR["meter.active_series"])).toEqual([
      "42.000",
      "50.000",
      ptBR["usage.state.warning"],
    ]);
    expect(await cells(ptBR["meter.planner_seats"])).toEqual(["8", "12", ptBR["usage.state.ok"]]);
    expect(await cells(ptBR["meter.storage_bytes"])).toEqual(["1,5 GB", ptBR["usage.noLimit"], ""]);
    expect(screen.getByRole("region", { name: /^Uso em dez/ })).toBeInTheDocument();
  });

  it("offers a first plan to a tenant without one", async () => {
    const service = new FakeService();
    service.plan = undefined;
    await openConsole(`/tenants/${ACME}`, service);

    const plan = await screen.findByRole("region", { name: ptBR["plan.title"] });
    expect(within(plan).getByText(ptBR["plan.none"])).toBeInTheDocument();
    expect(within(plan).getByRole("button", { name: ptBR["change.open"] })).toBeInTheDocument();
  });

  it("offers no change of a tenant that is being erased", async () => {
    const service = new FakeService();
    service.tenants = service.tenants.map((tenant) => ({ ...tenant, status: "erasing" as const }));
    await openConsole(`/tenants/${ACME}`, service);

    expect(await screen.findByText(ptBR["change.error.tenant_erased"])).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: ptBR["change.open"] })).toBeNull();
  });

  it("says that a tenant does not exist", async () => {
    await openConsole("/tenants/9a1b2c3d-0000-4000-8000-00000000ffff");
    expect(await screen.findByRole("alert")).toHaveTextContent(ptBR["error.tenant_not_found"]);
    expect(await axeViolations()).toEqual([]);
  });

  it("says that a page does not exist", async () => {
    await openConsole("/invoices");
    expect(
      await screen.findByRole("heading", { name: ptBR["notFound.title"] }),
    ).toBeInTheDocument();
    expect(await axeViolations()).toEqual([]);
  });
});
