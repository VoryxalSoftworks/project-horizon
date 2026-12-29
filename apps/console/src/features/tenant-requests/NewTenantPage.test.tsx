import { fireEvent, screen, waitFor } from "@testing-library/react";
import { axeViolations } from "@horizon/web-kit/testing";
import { afterEach, beforeEach, describe, expect, it } from "vitest";

import { FakeService, openConsole, problem, ptBR } from "../../test/console";

beforeEach(() => {
  localStorage.setItem("horizon.locale", "pt-BR");
});

afterEach(() => {
  localStorage.clear();
  sessionStorage.clear();
});

const type = (id: "tenants.name" | "tenants.slug", value: string) => {
  fireEvent.change(screen.getByLabelText(ptBR[id]), { target: { value } });
};
const press = (id: "tenantRequests.review" | "tenantRequests.confirm" | "change.back") => {
  fireEvent.click(screen.getByRole("button", { name: ptBR[id] }));
};

/** Opens the form, types a tenant and reviews it. */
async function review(service = new FakeService()): Promise<FakeService> {
  await openConsole("/tenant-requests/new", service);
  await screen.findByLabelText(ptBR["tenants.name"]);
  type("tenants.name", "  Globex  ");
  type("tenants.slug", " Globex ");
  press("tenantRequests.review");
  await screen.findByRole("button", { name: ptBR["tenantRequests.confirm"] });
  return service;
}

const refusing = (answer: () => Response | Promise<Response>) => {
  const service = new FakeService();
  service.instead = (request) => (request.method === "POST" ? answer() : undefined);
  return service;
};

describe("asking for a tenant", () => {
  it("is reached from the list of tenants", async () => {
    await openConsole("/tenants");
    fireEvent.click(await screen.findByRole("link", { name: ptBR["tenantRequests.new"] }));

    expect(await screen.findByLabelText(ptBR["tenants.name"])).toBeInTheDocument();
    expect(await axeViolations()).toEqual([]);
  });

  it("sends nothing before the confirmation, then opens the request", async () => {
    const service = await review();

    expect(service.wanted).toEqual([]);
    expect(screen.getByText("Globex")).toBeInTheDocument();
    expect(screen.getByText("globex")).toBeInTheDocument();
    expect(screen.getByText(ptBR["tenantRequests.slugStays"])).toBeInTheDocument();
    expect(await axeViolations()).toEqual([]);

    press("tenantRequests.confirm");
    expect(await screen.findByText(ptBR["tenantRequests.now.waiting"])).toBeInTheDocument();
    expect(service.wanted).toEqual([{ slug: "globex", name: "Globex" }]);
    expect(window.location.pathname).toBe(`/tenant-requests/${service.requests[0]?.id ?? ""}`);
  });

  it("does not go on with a name or a short name that cannot be", async () => {
    const { service } = await openConsole("/tenant-requests/new");
    await screen.findByLabelText(ptBR["tenants.name"]);
    type("tenants.name", "   ");
    type("tenants.slug", "9 açaí");
    press("tenantRequests.review");

    expect(await screen.findByText(ptBR["tenantRequests.error.invalid_slug"])).toBeInTheDocument();
    expect(screen.getByLabelText(ptBR["tenants.name"])).toBeInvalid();
    expect(service.wanted).toEqual([]);
    expect(await axeViolations()).toEqual([]);
  });

  it("goes back with what was typed", async () => {
    await review();
    press("change.back");
    expect(await screen.findByLabelText(ptBR["tenants.slug"])).toHaveValue("globex");
  });

  it.each(["tenant_slug_taken", "tenant_request_open"] as const)(
    "says %s at the field of the short name",
    async (code) => {
      const service = await review(refusing(() => problem(409, code)));
      press("tenantRequests.confirm");

      const field = await screen.findByLabelText(ptBR["tenants.slug"]);
      expect(field).toBeInvalid();
      expect(field).toHaveAccessibleDescription(
        expect.stringContaining(ptBR[`tenantRequests.error.${code}`]) as string,
      );
      type("tenants.slug", "globex-br");
      expect(screen.getByLabelText(ptBR["tenants.slug"])).toBeValid();
      expect(service.wanted).toHaveLength(1);
      expect(await axeViolations()).toEqual([]);
    },
  );

  it("says when too many wait", async () => {
    await review(refusing(() => problem(409, "tenant_requests_full")));
    press("tenantRequests.confirm");
    expect(await screen.findByRole("alert")).toHaveTextContent(
      ptBR["tenantRequests.error.tenant_requests_full"],
    );
  });

  it("says that a lost answer may be a recorded request, and sends the same again", async () => {
    const service = await review(refusing(() => Promise.reject(new TypeError("network"))));
    press("tenantRequests.confirm");
    expect(await screen.findByRole("alert")).toHaveTextContent(
      ptBR["tenantRequests.error.unknown"],
    );

    service.instead = () => undefined;
    await waitFor(() => {
      const button = screen.getByRole("button", { name: ptBR["tenantRequests.confirm"] });
      expect(button).toHaveAttribute("aria-disabled", "false"); // the one before has ended
    });
    press("tenantRequests.confirm");
    expect(await screen.findByText(ptBR["tenantRequests.now.waiting"])).toBeInTheDocument();
    expect(service.wanted[1]).toEqual(service.wanted[0]);
  });
});
