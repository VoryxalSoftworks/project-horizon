import { fireEvent, screen, waitFor, within } from "@testing-library/react";
import { axeViolations } from "@horizon/web-kit/testing";
import { afterEach, beforeEach, describe, expect, it } from "vitest";

import { FakeService, openConsole, problem, ptBR } from "../../test/console";
import type { Tenant } from "./api";

beforeEach(() => {
  localStorage.setItem("horizon.locale", "pt-BR");
});

afterEach(() => {
  localStorage.clear();
  sessionStorage.clear();
});

function several(count: number): Tenant[] {
  return Array.from({ length: count }, (_, i) => ({
    id: `9a1b2c3d-0000-4000-8000-${String(i).padStart(12, "0")}`,
    slug: `cliente-${String(i)}`,
    name: `Cliente ${String(i)}`,
    status: i === 1 ? "closing" : "active",
    created_at: "2026-11-05T12:00:00Z",
  }));
}

const search = (text: string) => {
  fireEvent.change(screen.getByLabelText(ptBR["tenants.searchLabel"]), { target: { value: text } });
  fireEvent.click(screen.getByRole("button", { name: ptBR["tenants.search"] }));
};
const lists = ({ asked }: FakeService) => asked.filter((one) => one.includes("/tenants"));

describe("the list of tenants", () => {
  it("opens at /tenants and shows each one with its status", async () => {
    const service = new FakeService();
    service.tenants = several(2);
    await openConsole("/", service);

    const row = (await screen.findByRole("link", { name: "cliente-1" })).closest("tr");
    expect(window.location.pathname).toBe("/tenants");
    expect(row).not.toBeNull();
    expect(within(row as HTMLElement).getByText("Cliente 1")).toBeInTheDocument();
    expect(within(row as HTMLElement).getByText(ptBR["status.closing"])).toBeInTheDocument();
    expect(within(row as HTMLElement).getByText("05/11/2026")).toBeInTheDocument();
    expect(await axeViolations()).toEqual([]);
  });

  it("finds tenants by the start of their short name, which stays in the address", async () => {
    const service = new FakeService();
    service.tenants = [...service.tenants, ...several(3)];
    await openConsole("/tenants", service);
    await screen.findByRole("link", { name: "cliente-0" });
    search("  ACM ");

    await waitFor(() => {
      expect(screen.queryByRole("link", { name: "cliente-0" })).toBeNull();
    });
    expect(await screen.findByRole("link", { name: "acme" })).toBeInTheDocument();
    expect(window.location.search).toBe("?slug=acm");
    expect(lists(service).at(-1)).toBe("GET /console/v1/tenants?limit=50&slug=acm");

    fireEvent.click(screen.getByRole("link", { name: ptBR["tenants.all"] }));
    expect(await screen.findByRole("link", { name: "cliente-0" })).toBeInTheDocument();
    expect(screen.getByLabelText(ptBR["tenants.searchLabel"])).toHaveValue("");
  });

  it("says when nothing starts with it", async () => {
    await openConsole("/tenants?slug=zeta");
    expect(await screen.findByText("Nenhum cliente começa com “zeta”.")).toBeInTheDocument();
    expect(await axeViolations()).toEqual([]);
  });

  it("does not send what cannot be a short name", async () => {
    const { service } = await openConsole("/tenants");
    await screen.findByRole("link", { name: "acme" });
    const before = service.asked.length;
    search("açaí & cia");

    expect(screen.getByLabelText(ptBR["tenants.searchLabel"])).toBeInvalid();
    expect(screen.getByText(ptBR["tenants.searchInvalid"])).toBeInTheDocument();
    expect(service.asked).toHaveLength(before);
    expect(await axeViolations()).toEqual([]);
  });

  it("grows a page at a time", async () => {
    const service = new FakeService();
    const all = several(60);
    service.instead = (request) => {
      const { pathname, searchParams } = new URL(request.url);
      if (pathname !== "/console/v1/tenants") return undefined;
      return searchParams.has("cursor")
        ? Response.json({ items: all.slice(50), next_cursor: null })
        : Response.json({ items: all.slice(0, 50), next_cursor: "next" });
    };
    await openConsole("/tenants", service);
    fireEvent.click(await screen.findByRole("button", { name: ptBR["common.more"] }));

    expect(await screen.findByRole("link", { name: "cliente-59" })).toBeInTheDocument();
    expect(lists(service)).toEqual([
      "GET /console/v1/tenants?limit=50",
      "GET /console/v1/tenants?limit=50&cursor=next",
    ]);
  });

  it("says why the list did not come, and reads it again", async () => {
    const service = new FakeService();
    service.instead = (request) =>
      request.url.includes("/tenants") ? problem(500, "internal_error") : undefined;
    await openConsole("/tenants", service);

    expect(await screen.findByRole("alert")).toHaveTextContent(ptBR["error.generic"]);
    expect(await axeViolations()).toEqual([]);
    service.instead = () => undefined;
    fireEvent.click(screen.getByRole("button", { name: ptBR["common.retry"] }));
    expect(await screen.findByRole("link", { name: "acme" })).toBeInTheDocument();
  });
});
