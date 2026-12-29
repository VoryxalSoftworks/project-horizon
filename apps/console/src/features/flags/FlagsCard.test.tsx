import { fireEvent, screen, within } from "@testing-library/react";
import { axeViolations } from "@horizon/web-kit/testing";
import { afterEach, beforeEach, describe, expect, it } from "vitest";

import { ACME, FakeService, flag, openConsole, problem, ptBR } from "../../test/console";

beforeEach(() => {
  localStorage.setItem("horizon.locale", "pt-BR");
});

afterEach(() => {
  localStorage.clear();
  sessionStorage.clear();
});

const card = () => screen.findByRole("region", { name: ptBR["flags.title"] });

async function openFlags(service: FakeService): Promise<HTMLElement> {
  await openConsole(`/tenants/${ACME}`, service);
  return card();
}

describe("a tenant's feature flags", () => {
  it("shows each flag with what decided it", async () => {
    const service = new FakeService();
    service.flags = [
      flag("forecasting.review", { environment: true, tenant_choice: false }),
      flag("planning.scenarios", { tenant: true }),
      flag("planning.sharing", { tenant: true, platform: false, version: "3" }),
    ];
    const region = await openFlags(service);

    await within(region).findByRole("rowheader", { name: /forecasting\.review/ });
    const rows = within(region)
      .getAllByRole("row")
      .slice(1)
      .map((row) => [...row.children].slice(0, 4).map((cell) => cell.textContent));
    expect(rows).toEqual([
      [
        "forecasting.reviewwhat forecasting.review switches",
        "Ligado",
        "Padrão do ambiente",
        "31/03/2027",
      ],
      ["planning.scenarioswhat planning.scenarios switches", "Ligado", "Cliente", "31/03/2027"],
      ["planning.sharingwhat planning.sharing switches", "Desligado", "Horizon", "31/03/2027"],
    ]);
    expect(await axeViolations()).toEqual([]);
  });

  it("says when there is no flag", async () => {
    const region = await openFlags(new FakeService());

    expect(await within(region).findByText(ptBR["flags.empty"])).toBeInTheDocument();
    expect(await axeViolations()).toEqual([]);
  });

  it("a failure leaves the plan on the page, and can be tried again", async () => {
    const service = new FakeService();
    service.flags = [flag("planning.scenarios")];
    service.instead = (request) =>
      request.url.includes("/feature-flags") ? problem(500, "internal") : undefined;
    const region = await openFlags(service);

    expect(await within(region).findByRole("alert")).toHaveTextContent(ptBR["error.generic"]);
    expect(screen.getByRole("region", { name: ptBR["plan.title"] })).toBeInTheDocument();
    service.instead = () => undefined;
    fireEvent.click(within(region).getByRole("button", { name: ptBR["common.retry"] }));
    expect(
      await within(region).findByRole("rowheader", { name: /planning\.scenarios/ }),
    ).toBeInTheDocument();
  });

  it("offers no change for a tenant that is being erased", async () => {
    const service = new FakeService();
    service.tenants = service.tenants.map((tenant) => ({ ...tenant, status: "erasing" }));
    service.flags = [flag("planning.scenarios")];
    const region = await openFlags(service);

    await within(region).findByRole("rowheader", { name: /planning\.scenarios/ });
    expect(within(region).queryByRole("button")).toBeNull();
  });
});
