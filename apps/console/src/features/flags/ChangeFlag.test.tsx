import { fireEvent, screen, waitFor, within } from "@testing-library/react";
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

const KEY = "planning.scenarios";
const button = (id: keyof typeof ptBR) => screen.getByRole("button", { name: ptBR[id] });
const pick = (value: "on" | "off" | "none") => {
  fireEvent.change(screen.getByLabelText(ptBR["flags.decision"]), { target: { value } });
};
const confirm = () => {
  fireEvent.click(button("change.confirm"));
};
const isPut = (request: Request) => request.method === "PUT";

/** Opens the change of a flag that the tenant turned on. */
async function openChange(over: Parameters<typeof flag>[1] = { tenant: true }) {
  const service = new FakeService();
  service.flags = [flag("forecasting.review"), flag(KEY, over)];
  await openConsole(`/tenants/${ACME}`, service);
  fireEvent.click(await screen.findByRole("button", { name: `Mudar ${KEY}` }));
  return service;
}

/** What the tenant has and will have: the heading of each column, and under it on or off and who decided it. */
function comparison(): (string | null)[][] {
  return within(screen.getByRole("form"))
    .getAllByRole("row")
    .map((row) => [...row.children].slice(1).map((cell) => cell.textContent));
}

const done = () => screen.findByText(ptBR["flags.done"]);

describe("deciding a flag for a tenant", () => {
  it("sends nothing before the confirmation", async () => {
    const service = await openChange();
    pick("off");
    expect(service.decided).toEqual([]);
    confirm();

    const said = await done();
    await waitFor(() => {
      expect(said).toHaveFocus();
    });
    expect(service.decided).toEqual([{ key: KEY, version: '"none"', enabled: false }]);
    expect(screen.queryByRole("form")).toBeNull();
    const row = screen.getByRole("rowheader", { name: new RegExp(KEY) }).closest("tr");
    expect(row).toHaveTextContent("DesligadoHorizon");
  });

  it("says what the tenant will have, and who will have decided it", async () => {
    await openChange({ tenant: true, platform: false, version: "1" });
    expect(await axeViolations()).toEqual([]);

    pick("on");
    expect(comparison()).toEqual([
      [ptBR["change.before"], ptBR["change.after"]],
      ["Desligado", "Ligado"],
      ["Horizon", "Horizon"],
    ]);
    pick("none"); // back to the tenant's own choice
    expect(comparison().slice(1)).toEqual([
      ["Desligado", "Ligado"],
      ["Horizon", "Cliente"],
    ]);
  });

  it("gives back a decision to the environment when the tenant made no choice", async () => {
    const service = await openChange({ platform: true, version: "1" });
    pick("none");
    expect(comparison().slice(1)).toEqual([
      ["Ligado", "Desligado"],
      ["Horizon", "Padrão do ambiente"],
    ]);
    confirm();

    await done();
    expect(service.decided).toEqual([{ key: KEY, version: '"1"', enabled: null }]);
  });

  it("shows a decision made meanwhile and keeps the draft", async () => {
    const service = await openChange();
    pick("off");
    service.decideByOther(KEY, true);
    confirm();

    const alert = await screen.findByText(ptBR["flags.conflict"]);
    await waitFor(() => {
      expect(alert).toHaveFocus();
    });
    expect(service.flags[1]?.platform).toBe(true); // not overwritten
    expect(comparison()).toEqual([
      [ptBR["change.seen"], ptBR["change.before"], ptBR["change.after"]],
      ["Ligado", "Ligado", "Desligado"],
      ["Cliente", "Horizon", "Horizon"],
    ]);
    expect(await axeViolations()).toEqual([]);
    expect(service.decided).toHaveLength(1); // nothing goes again by itself

    confirm();
    await done();
    expect(service.decided.at(-1)).toEqual({ key: KEY, version: '"1"', enabled: false });
  });

  it("a lost answer is looked up: the decision is there", async () => {
    const service = await openChange();
    pick("off");
    service.instead = (request) => {
      if (!isPut(request)) return undefined;
      service.decideByOther(KEY, false); // it was made, and the answer did not arrive
      return Promise.reject(new TypeError("fetch failed"));
    };
    confirm();

    expect(await screen.findByText(ptBR["flags.already"])).toBeInTheDocument();
    expect(service.decided).toHaveLength(1);
  });

  it("a lost answer is looked up: the decision is not there, and can be sent again", async () => {
    const service = await openChange();
    pick("off");
    service.instead = (request) =>
      isPut(request) ? Promise.reject(new TypeError("fetch failed")) : undefined;
    confirm();

    expect(await screen.findByRole("alert")).toHaveTextContent(ptBR["flags.error.unknown"]);
    service.instead = () => undefined;
    confirm();
    await done();
    expect(service.flags[1]?.platform).toBe(false);
  });

  it("does not say that nothing was saved, when the answer was lost and somebody else decided", async () => {
    const service = await openChange();
    pick("off");
    service.instead = (request) => {
      if (!isPut(request)) return undefined;
      service.decideByOther(KEY, false);
      service.decideByOther(KEY, true);
      return Promise.reject(new TypeError("fetch failed"));
    };
    confirm();

    expect(await screen.findByText(ptBR["flags.conflictUnknown"])).toBeInTheDocument();
  });

  it("says that the decision was saved, also when the flags can't be read afterwards", async () => {
    const service = await openChange();
    pick("off");
    let isSent = false;
    service.instead = (request) => {
      if (isPut(request)) isSent = true;
      return isSent && !isPut(request) ? problem(500, "internal") : undefined;
    };
    confirm();

    expect(await screen.findByRole("alert")).toHaveTextContent(ptBR["error.generic"]);
    expect(screen.getByText(ptBR["flags.done"])).toBeInTheDocument();
  });

  it.each([
    ["tenant_erased", 409],
    ["flag_not_found", 404],
  ] as const)("says why the service refused: %s", async (code, status) => {
    const service = await openChange();
    pick("off");
    service.instead = (request) => (isPut(request) ? problem(status, code) : undefined);
    confirm();

    expect(await screen.findByRole("alert")).toHaveTextContent(ptBR[`flags.error.${code}`]);
  });

  it("has nothing to confirm when nothing changes", async () => {
    const service = await openChange();
    confirm();

    expect(await screen.findByRole("alert")).toHaveTextContent(ptBR["flags.noChange"]);
    expect(service.decided).toEqual([]);
  });

  it("gives the focus back to the flag's button when it is closed", async () => {
    await openChange();
    fireEvent.click(button("common.close"));
    await waitFor(() => {
      expect(screen.getByRole("button", { name: `Mudar ${KEY}` })).toHaveFocus();
    });
  });
});
