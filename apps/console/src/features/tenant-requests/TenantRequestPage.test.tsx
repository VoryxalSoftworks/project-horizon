import { act, fireEvent, screen } from "@testing-library/react";
import { axeViolations } from "@horizon/web-kit/testing";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { ACME, FakeService, openConsole, problem, ptBR, request } from "../../test/console";
import type { Reason, TenantRequest } from "./api";
import { reasonText } from "./words";

beforeEach(() => {
  localStorage.setItem("horizon.locale", "pt-BR");
  vi.useFakeTimers({ shouldAdvanceTime: true });
});

afterEach(() => {
  vi.useRealTimers();
  localStorage.clear();
  sessionStorage.clear();
});

async function open(over: Partial<TenantRequest> = {}): Promise<FakeService> {
  const service = new FakeService();
  service.requests = [request(over)];
  await openConsole(`/tenant-requests/${request().id}`, service);
  await screen.findByRole("heading", { name: "Globex" });
  return service;
}

/** What the provisioner does meanwhile. The page looks again after its own wait. */
async function becomes(service: FakeService, over: Partial<TenantRequest>): Promise<void> {
  service.requests = service.requests.map((one) => ({ ...one, ...over }));
  await act(async () => {
    await vi.advanceTimersByTimeAsync(3_500);
  });
}

/** Every reason of the service: the compiler wants the ones it adds. */
const REASONS: Record<Reason, true> = {
  slug_taken: true,
  organization_conflict: true,
  invalid_request: true,
  identity_provider_refused: true,
  identity_provider_unavailable: true,
  key_service_unavailable: true,
  clickhouse_unavailable: true,
  clickhouse_refused: true,
  daily_limit: true,
  unexpected: true,
};
const ended = { ended_at: "2026-12-29T12:00:00Z" };
const status = () => screen.getByRole("status");
const looks = ({ asked }: FakeService) =>
  asked.filter((one) => one.startsWith("GET /console/v1/tenant-requests/")).length;

describe("a request for a tenant", () => {
  it("is followed until the tenant is active", async () => {
    const service = await open();
    expect(status()).toHaveTextContent(ptBR["tenantRequests.now.waiting"]);
    expect(screen.getByText(/platform-admin-1/)).toBeInTheDocument();

    await becomes(service, { state: "creating", attempts: 1 });
    expect(status()).toHaveTextContent(ptBR["tenantRequests.now.creating"]);

    await becomes(service, { state: "done", tenant_id: ACME, ...ended });
    expect(status()).toHaveTextContent(ptBR["tenantRequests.now.done"]);
    const looked = looks(service);
    await becomes(service, {});
    expect(looks(service)).toBe(looked); // nothing more to look for

    fireEvent.click(screen.getByRole("link", { name: ptBR["tenantRequests.openTenant"] }));
    expect(await screen.findByRole("heading", { name: "Acme Foods" })).toBeInTheDocument();
  });

  it("has words for every reason of the service", async () => {
    for (const reason of Object.keys(REASONS))
      expect(reasonText(reason)).toBe(`tenantRequests.reason.${reason}`);
    expect(reasonText("of another version")).toBe("tenantRequests.reason.unexpected");

    await open({ state: "failed", reason: "organization_conflict", attempts: 1, ...ended });
    expect(status()).toHaveTextContent(ptBR["tenantRequests.reason.organization_conflict"]);
    expect(await axeViolations()).toEqual([]);
  });

  it("says when the next attempt is after an outage", async () => {
    const next = new Date(Date.now() + 60_000);
    await open({
      reason: "identity_provider_unavailable",
      attempts: 1,
      next_attempt_at: next.toISOString(),
    });
    const time = next.toLocaleTimeString("pt-BR", { hour: "2-digit", minute: "2-digit" });
    expect(status()).toHaveTextContent(ptBR["tenantRequests.reason.identity_provider_unavailable"]);
    expect(status()).toHaveTextContent(`Nova tentativa às ${time}.`);
    expect(await axeViolations()).toEqual([]);
  });

  it.each(["waiting", "creating"] as const)("says when nobody works on it: %s", async (state) => {
    await open({ state, late: true });
    expect(status()).toHaveTextContent(ptBR["tenantRequests.slow"]);
    expect(await axeViolations()).toEqual([]);
  });

  it("leads to the last request when it was repeated, and offers no other repeat", async () => {
    const service = new FakeService();
    service.requests = [
      request({ id: ACME, state: "done", tenant_id: ACME, ...ended }),
      request({
        state: "failed",
        reason: "clickhouse_unavailable",
        attempts: 6,
        tenant_id: ACME,
        repeated_by: ACME,
        ...ended,
      }),
    ];
    await openConsole(`/tenant-requests/${request().id}`, service);
    expect(await screen.findByText(ptBR["tenantRequests.repeated"])).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: ptBR["common.retry"] })).toBeNull();
    expect(screen.queryByText(ptBR["tenantRequests.unfinished"])).toBeNull();

    fireEvent.click(screen.getByRole("link", { name: ptBR["tenantRequests.openLast"] }));
    expect(await screen.findByText(ptBR["tenantRequests.now.done"])).toBeInTheDocument();
  });

  it("asks for the same tenant again after a failure", async () => {
    const service = await open({
      state: "failed",
      reason: "clickhouse_unavailable",
      attempts: 6,
      tenant_id: ACME,
      ...ended,
    });
    expect(status()).toHaveTextContent("Foram 6 tentativas.");
    expect(status()).toHaveTextContent(ptBR["tenantRequests.unfinished"]);

    fireEvent.click(screen.getByRole("button", { name: ptBR["common.retry"] }));
    expect(await screen.findByText(ptBR["tenantRequests.now.waiting"])).toBeInTheDocument();
    expect(service.wanted).toEqual([{ slug: "globex", name: "Globex" }]);
    expect(window.location.pathname).not.toContain(request().id);
  });

  it("says why it could not be asked for again", async () => {
    const service = await open({ state: "failed", reason: "unexpected", attempts: 6, ...ended });
    service.instead = () => problem(409, "tenant_slug_taken");
    fireEvent.click(screen.getByRole("button", { name: ptBR["common.retry"] }));
    expect(await screen.findByRole("alert")).toHaveTextContent(
      ptBR["tenantRequests.error.tenant_slug_taken"],
    );
  });

  it("offers another short name when this one is taken", async () => {
    await open({ state: "failed", reason: "slug_taken", attempts: 1, ...ended });
    expect(screen.queryByRole("button", { name: ptBR["common.retry"] })).toBeNull();
    expect(screen.getByRole("link", { name: ptBR["tenantRequests.another"] })).toHaveAttribute(
      "href",
      "/tenant-requests/new",
    );
  });

  it("keeps what it knows, and keeps looking, while the service does not answer", async () => {
    const service = await open();
    service.instead = () => problem(500, "internal_error");
    await becomes(service, {});
    expect(screen.getByText(ptBR["tenantRequests.stale"])).toBeInTheDocument();
    expect(status()).toHaveTextContent(ptBR["tenantRequests.now.waiting"]);

    service.instead = () => undefined;
    await becomes(service, { state: "done", tenant_id: ACME, ...ended });
    expect(status()).toHaveTextContent(ptBR["tenantRequests.now.done"]);
    expect(screen.queryByText(ptBR["tenantRequests.stale"])).toBeNull();
  });

  it("says when there is no such request", async () => {
    await openConsole(`/tenant-requests/${ACME}`);
    expect(await screen.findByRole("alert")).toHaveTextContent(
      ptBR["error.tenant_request_not_found"],
    );
  });
});

describe("the list of requests", () => {
  it("shows each one with its state and leads to it", async () => {
    const service = new FakeService();
    service.requests = [
      request({ state: "failed", reason: "slug_taken", ...ended }),
      request({ id: ACME, slug: "initech", name: "Initech" }),
    ];
    await openConsole("/tenant-requests", service);
    expect(await screen.findByText(ptBR["tenantRequests.state.failed"])).toBeInTheDocument();
    expect(await axeViolations()).toEqual([]);

    fireEvent.click(screen.getByRole("link", { name: "initech" }));
    expect(await screen.findByRole("heading", { name: "Initech" })).toBeInTheDocument();
  });

  it("says when there is none", async () => {
    await openConsole("/tenant-requests");
    expect(await screen.findByText(ptBR["tenantRequests.empty"])).toBeInTheDocument();
  });
});
