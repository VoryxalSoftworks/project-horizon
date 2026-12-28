import { fireEvent, screen, waitFor, within } from "@testing-library/react";
import { axeViolations } from "@horizon/web-kit/testing";
import { afterEach, beforeEach, describe, expect, it } from "vitest";

import { ACME, FakeService, openConsole, problem, PROFISSIONAL, ptBR } from "../../test/console";
import type { PlanChange } from "./api";

beforeEach(() => {
  localStorage.setItem("horizon.locale", "pt-BR");
});

afterEach(() => {
  localStorage.clear();
  sessionStorage.clear();
});

const button = (id: keyof typeof ptBR) => screen.getByRole("button", { name: ptBR[id] });
const field = (id: keyof typeof ptBR) => screen.getByLabelText(ptBR[id]);
const type = (id: keyof typeof ptBR, value: string) => {
  fireEvent.change(field(id), { target: { value } });
};

/** Opens the form on Acme's page. */
async function openForm(service = new FakeService()): Promise<FakeService> {
  await openConsole(`/tenants/${ACME}`, service);
  fireEvent.click(await screen.findByRole("button", { name: ptBR["change.open"] }));
  return service;
}

/** Asks for Enterprise with 300,000 series, and goes on to the comparison. */
const WANTED: PlanChange = {
  plan: "enterprise",
  active_series_limit: 300_000,
  planner_seats_limit: null,
};
function fill({ plan, active_series_limit, planner_seats_limit }: PlanChange = WANTED) {
  type("change.field.plan", plan);
  type("change.field.active_series", active_series_limit?.toString() ?? "");
  type("change.field.planner_seats", planner_seats_limit?.toString() ?? "");
  fireEvent.click(button("change.review"));
}

/** The comparison: the heading of each column, and each row under them. */
function comparison(): string[][] {
  const form = screen.getByRole("form", { name: "Confirmar a mudança de Acme Foods" });
  return within(form)
    .getAllByRole("row")
    .map((row) => [...row.children].slice(1).map((cell) => cell.textContent));
}

const made = () => screen.findByText(ptBR["change.done"]);

describe("changing a tenant's plan and limits", () => {
  it("sends nothing before the confirmation", async () => {
    const service = await openForm();
    fill();
    expect(comparison()).not.toHaveLength(0);
    expect(service.sent).toEqual([]);

    fireEvent.click(button("change.back"));
    expect(field("change.field.active_series")).toHaveValue("300000"); // what was typed is kept
    fireEvent.click(button("change.review"));
    fireEvent.click(button("change.confirm"));

    await made();
    await waitFor(() => {
      expect(screen.getByText(ptBR["change.done"])).toHaveFocus();
    });
    expect(service.sent).toEqual([{ version: '"v1"', change: WANTED }]);
    expect(screen.getByText("300.000 (próprio do cliente)")).toBeInTheDocument();
    expect(screen.queryByRole("form")).toBeNull();
  });

  it("shows each value before and after, and whose limit it is", async () => {
    await openForm();
    expect(await axeViolations()).toEqual([]);
    fill();

    expect(comparison()).toEqual([
      [ptBR["change.before"], ptBR["change.after"]],
      ["Profissional", "Enterprise"],
      ["50.000 (do plano)", "300.000 (próprio do cliente)"],
      ["12 (próprio do cliente)", "30 (do plano)"],
    ]);
    expect(await axeViolations()).toEqual([]);
  });

  it("shows a change made meanwhile and keeps the draft", async () => {
    const service = await openForm();
    fill();
    service.changeByOther({ ...PROFISSIONAL, planner_seats_limit: 20 });
    fireEvent.click(button("change.confirm"));

    const alert = await screen.findByText(ptBR["change.error.conflict"]);
    await waitFor(() => {
      expect(alert).toHaveFocus();
    });
    expect(service.plan).toEqual({ ...PROFISSIONAL, planner_seats_limit: 20 }); // not overwritten
    expect(comparison()).toEqual([
      [ptBR["change.seen"], ptBR["change.before"], ptBR["change.after"]],
      ["Profissional", "Profissional", "Enterprise"],
      ["50.000 (do plano)", "50.000 (do plano)", "300.000 (próprio do cliente)"],
      ["12 (próprio do cliente)", "20 (próprio do cliente)", "30 (do plano)"],
    ]);
    expect(await axeViolations()).toEqual([]);
    expect(service.sent).toHaveLength(1); // nothing goes again by itself

    fireEvent.click(button("change.confirm"));
    await made();
    expect(service.sent.at(-1)).toEqual({ version: '"v2"', change: WANTED });
    expect(service.plan).toEqual(WANTED);
  });

  it("does not say that nothing was saved, when the answer was lost and somebody else changed it", async () => {
    const service = await openForm();
    fill();
    service.instead = (request) => {
      if (request.method !== "PUT") return undefined;
      service.changeByOther(WANTED); // made, then changed again by somebody else, and no answer arrived
      service.changeByOther({ ...PROFISSIONAL, planner_seats_limit: 20 });
      return Promise.reject(new TypeError("fetch failed"));
    };
    fireEvent.click(button("change.confirm"));

    expect(await screen.findByText(ptBR["change.error.conflictUnknown"])).toBeInTheDocument();
    expect(screen.queryByText(ptBR["change.error.conflict"])).toBeNull();
  });

  it("goes on showing the plan as it was opened, however often others change it", async () => {
    const service = await openForm();
    fill();
    for (const seats of [20, 25]) {
      service.changeByOther({ ...PROFISSIONAL, planner_seats_limit: seats });
      fireEvent.click(button("change.confirm"));
      await waitFor(() => {
        expect(comparison()[3]).toEqual([
          "12 (próprio do cliente)",
          `${String(seats)} (próprio do cliente)`,
          "30 (do plano)",
        ]);
        expect(button("change.confirm")).toHaveAttribute("aria-disabled", "false");
      });
    }
    expect(service.sent).toHaveLength(2);
  });

  it("says that the change was made, also when the tenant can't be read afterwards", async () => {
    const service = await openForm();
    fill();
    let isSent = false;
    service.instead = (request) => {
      if (request.method === "PUT") isSent = true;
      return isSent && request.method === "GET" ? problem(500, "internal") : undefined;
    };
    fireEvent.click(button("change.confirm"));

    expect(await screen.findByRole("alert")).toHaveTextContent(ptBR["error.generic"]);
    expect(screen.getByText(ptBR["change.done"])).toBeInTheDocument();
    service.instead = () => undefined;
    fireEvent.click(button("common.retry"));
    expect(await screen.findByText("300.000 (próprio do cliente)")).toBeInTheDocument();
  });

  it("says so when somebody else already made the same change", async () => {
    const service = await openForm();
    fill();
    service.changeByOther(WANTED);
    fireEvent.click(button("change.confirm"));

    expect(await screen.findByText(ptBR["change.error.already"])).toBeInTheDocument();
    expect(screen.queryByRole("form")).toBeNull();
  });

  it("a lost answer is looked up: the change is there", async () => {
    const service = await openForm();
    fill();
    service.instead = (request) => {
      if (request.method !== "PUT") return undefined;
      service.changeByOther(WANTED); // it was made, and the answer did not arrive
      return Promise.reject(new TypeError("fetch failed"));
    };
    fireEvent.click(button("change.confirm"));

    expect(await screen.findByText(ptBR["change.error.already"])).toBeInTheDocument();
    expect(service.sent).toHaveLength(1);
  });

  it("a lost answer is looked up: the change is not there, and can be sent again", async () => {
    const service = await openForm();
    fill();
    service.instead = (request) =>
      request.method === "PUT" ? Promise.reject(new TypeError("fetch failed")) : undefined;
    fireEvent.click(button("change.confirm"));

    // It may still be under way, so the screen does not say that it was not made.
    expect(await screen.findByRole("alert")).toHaveTextContent(ptBR["change.error.unknown"]);
    service.instead = () => undefined;
    fireEvent.click(button("change.confirm"));
    await made();
    expect(service.plan).toEqual(WANTED);
  });

  it("says that it does not know, while nothing answers", async () => {
    const service = await openForm();
    fill();
    service.instead = () => Promise.reject(new TypeError("fetch failed"));
    fireEvent.click(button("change.confirm"));

    expect(await screen.findByRole("alert")).toHaveTextContent(ptBR["change.error.unknown"]);
  });

  it.each([
    ["tenant_erased", 409],
    ["invalid_plan", 422],
  ] as const)("says why the service refused: %s", async (code, status) => {
    const service = await openForm();
    fill();
    service.instead = (request) => (request.method === "PUT" ? problem(status, code) : undefined);
    fireEvent.click(button("change.confirm"));

    expect(await screen.findByRole("alert")).toHaveTextContent(ptBR[`change.error.${code}`]);
    expect(service.plan).toEqual(PROFISSIONAL);
  });

  it("sends once, however often it is confirmed", async () => {
    const service = await openForm();
    fill();
    fireEvent.click(button("change.confirm"));
    fireEvent.click(button("change.confirm"));
    await made();
    expect(service.sent).toHaveLength(1);
  });

  it.each(["0", "80.000", "-1", "2147483648", "dez"])(
    "does not take %s for a limit",
    async (typed) => {
      await openForm();
      type("change.field.active_series", typed);
      fireEvent.click(button("change.review"));

      expect(field("change.field.active_series")).toBeInvalid();
      expect(field("change.field.active_series")).toHaveAccessibleDescription(
        new RegExp(ptBR["change.field.invalid"]),
      );
      expect(await axeViolations()).toEqual([]);
    },
  );

  it("has nothing to confirm when nothing changes", async () => {
    const service = await openForm();
    fireEvent.click(button("change.review"));

    expect(screen.getByRole("alert")).toHaveTextContent(ptBR["change.noChange"]);
    expect(service.sent).toEqual([]);
  });

  it("gives a first plan to a tenant without one", async () => {
    const service = new FakeService();
    service.plan = undefined;
    await openForm(service);
    fireEvent.click(button("change.review"));
    expect(field("change.field.plan")).toBeInvalid();
    await waitFor(() => {
      expect(button("change.review")).toHaveAttribute("aria-disabled", "false");
    });
    fill({ plan: "essencial", active_series_limit: null, planner_seats_limit: null });

    expect(comparison()[1]).toEqual([ptBR["plan.none"], "Essencial"]);
    fireEvent.click(button("change.confirm"));
    await made();
  });

  it("warns that a smaller plan is already full, and keeps frozen plans for less time", async () => {
    const service = await openForm();
    fill({ plan: "essencial", active_series_limit: null, planner_seats_limit: 12 });

    expect(screen.getByText(ptBR["change.over.active_series"])).toBeInTheDocument();
    expect(screen.queryByText(ptBR["change.over.planner_seats"])).toBeNull();
    expect(screen.getByText(ptBR["change.keepsLess"])).toBeInTheDocument();
    expect(service.sent).toEqual([]);
  });

  it("says nothing of frozen plans when the contract says how long they stay", async () => {
    const service = new FakeService();
    service.frozenYears = 7;
    await openForm(service);
    fill({ plan: "essencial", active_series_limit: 60_000, planner_seats_limit: 12 });

    expect(screen.queryByText(ptBR["change.keepsLess"])).toBeNull();
  });

  it("gives the focus back when the form is closed", async () => {
    await openForm();
    fireEvent.click(button("common.close"));
    await waitFor(() => {
      expect(button("change.open")).toHaveFocus();
    });
  });
});
