/** Support access in the console: asking on the tenant's page, and looking while it is open. The service answers from
 * the accesses it keeps, and writes down each look. Everything is synthetic. */
import { act, fireEvent, screen, waitFor, within } from "@testing-library/react";
import { axeViolations } from "@horizon/web-kit/testing";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { ACME, FakeService, openConsole, problem, ptBR } from "../../test/console";
import type {
  SupportAccess,
  SupportAgent,
  SupportDelivery,
  SupportLoad,
  SupportMapping,
  SupportMappingVersion,
  SupportPlanVersion,
  SupportRun,
  SupportSchedule,
  SupportSettings,
  SupportWebhook,
} from "./api";
import { ANSWER_MS, ASK_MS } from "./LookPage";

const REASON = "A previsão de dezembro falhou";
const at = (hours: number) => new Date(Date.now() + hours * 3_600_000).toISOString();
const ACCESSES = `/console/v1/tenants/${ACME}/support-accesses`;
const LOOK = `/tenants/${ACME}/support/a-1`;

function access(change: Partial<SupportAccess> = {}): SupportAccess {
  return {
    id: "a-1",
    requested_by: "me",
    mine: true,
    reason: REASON,
    hours: 2,
    state: "waiting",
    requested_at: at(-1),
    answer_by: at(71),
    answered_at: null,
    ends_at: null,
    ended_at: null,
    ended_by: null,
    reads: 0,
    max_reads: 1000,
    list_version: null,
    ...change,
  };
}
const OPEN = {
  state: "open",
  answered_at: at(-0.5),
  ends_at: at(1.5),
  list_version: 2,
} as const;

const RUN: SupportRun = {
  id: "run-1",
  scope: "default",
  status: "failed",
  error_code: "history_too_short",
  as_of: "2026-12-07",
  horizon: 26,
  snapshot_id: "snapshot-1",
  inventory_snapshot_id: null,
  code_version: "0.38.0",
  created_at: "2026-12-28T12:00:00Z",
  finished_at: "2026-12-28T12:05:00Z",
  published_at: null,
};
const LOAD: SupportLoad = {
  id: "load-1",
  filename: "vendas.csv",
  file_format: "csv",
  size: 1000,
  status: "inspected",
  rejection: null,
  created_at: "2026-12-28T11:00:00Z",
  batch_id: "batch-1",
  dataset: "demand_history",
  batch_status: "quarantined",
  rows: 1234,
  problems: [{ rule: "required", column: "quantity", rows: 2 }],
  window_first: null,
  window_last: null,
  batch_created_at: "2026-12-28T11:01:00Z",
  batch_finished_at: "2026-12-28T11:02:00Z",
};

/** What the views that version 2 of the list added answer, by the path of each. */
const LATER = {
  "plan-versions": [
    {
      id: "plan-1",
      scope: "default",
      version: 3,
      name: "Plano de janeiro",
      status: "in_review",
      revision: 4,
      run_id: "run-1",
      based_on: null,
      created_at: at(-9),
      submitted_at: at(-8),
      review_due_at: at(20),
      published_at: null,
      freezes_at: null,
      superseded_at: null,
      frozen_at: null,
    } satisfies SupportPlanVersion,
  ],
  "forecast-schedules": [
    {
      scope: "default",
      every: "weekly",
      weekday: 0,
      at_time: "06:00:00",
      time_zone: "America/Sao_Paulo",
      paused: false,
      created_at: at(-9),
      updated_at: at(-9),
      next_start_at: at(9),
      failed_starts: 2,
    } satisfies SupportSchedule,
  ],
  agents: [
    {
      id: "agent-1",
      name: "Fábrica 1",
      status: "active",
      version: "0.4.0",
      created_at: at(-99),
      enrolment_expires_at: null,
      certificate_expires_at: at(99),
      last_seen_at: at(-1),
      revoked_at: null,
    } satisfies SupportAgent,
  ],
  "source-mappings": [
    {
      id: "mapping-1",
      agent_id: "agent-1",
      name: "Vendas",
      dataset: "demand_history",
      feeds: "demand_history:week:item_code",
      status: "active",
      latest_version: 2,
      approved_version: 1,
      created_at: at(-99),
      run_version: 1,
      run_code: "source_failed",
      run_database_code: "18456",
      ran_at: at(-1),
      read_through: "2026-12-20",
    } satisfies SupportMapping,
  ],
  webhooks: [
    {
      id: "webhook-1",
      host: "hooks.example.com",
      events: ["plan_version.published"],
      created_at: at(-99),
      failing_since: at(-1),
      disabled_at: null,
    } satisfies SupportWebhook,
  ],
  "webhook-deliveries": [
    {
      id: "delivery-1",
      webhook_id: "webhook-1",
      event_id: "event-1",
      event_type: "plan_version.published",
      event_at: at(-1),
      status: "failed",
      attempts: 6,
      next_attempt_at: null,
      response_status: 503,
      error_code: "http_status",
      created_at: at(-1),
      finished_at: at(0),
    } satisfies SupportDelivery,
  ],
};
const VERSION: SupportMappingVersion = {
  mapping_id: "mapping-1",
  version: 2,
  created_at: at(-9),
  approved_at: null,
  definition: { filters: [{ column: "D2_CLIENTE", op: "in", values: 3 }] },
};
const NOTHING_SAVED: SupportSettings = {
  referential_integrity: null,
  quality_changed_at: null,
  a_share: null,
  b_share: null,
  x_limit: null,
  y_limit: null,
  service_levels: null,
  segmentation_changed_at: null,
  lead_time_days: null,
  lead_time_deviation_days: null,
  review_days: null,
  inventory_changed_at: null,
};

let service: FakeService;
let settings: SupportSettings;
let accesses: SupportAccess[];
let sent: unknown[];
let looks: string[]; // what would be in the customer's log
let instead: ((request: Request) => Response | Promise<Response> | undefined) | undefined;

const page = (items: unknown[]) => Response.json({ items, next_cursor: null });

async function answer(request: Request): Promise<Response> {
  const other = instead?.(request);
  if (other !== undefined) return other;
  const path = new URL(request.url).pathname.slice(ACCESSES.length);
  if (path === "" && request.method === "GET") return page(accesses);
  if (path === "") {
    sent.push(await request.clone().json());
    accesses = [access({ id: "a-new" }), ...accesses];
    return Response.json(accesses[0], { status: 201 });
  }
  const [, id = "", what, item] = /^\/([^/:]+)(?:[/:]([^/]+))?(?:\/(.+))?$/.exec(path) ?? [];
  const found = accesses.find((one) => one.id === id);
  if (found === undefined) return problem(404, "support_access_not_found");
  if (what === undefined) return Response.json(found);
  if (what === "end") {
    sent.push(`end ${id}`);
    found.ended_by = found.state === "open" ? "platform" : null;
    found.state = found.state === "open" ? "ended" : "withdrawn";
    found.ended_at = at(0);
    return Response.json(found);
  }
  if (found.state !== "open") return problem(409, "support_access_wrong_state");
  looks.push(item === undefined ? what : `${what}/${item}`);
  found.reads += 1;
  if (what === "forecast-runs")
    return item === undefined
      ? page([RUN])
      : Response.json({ ...RUN, configuration: { season_length: 52 } });
  if (what === "settings") return Response.json(settings);
  if (what === "source-mappings" && item !== undefined) return page([VERSION]);
  if (what in LATER) return page(LATER[what as keyof typeof LATER]);
  if (what === "data-loads")
    return page([LOAD, { ...LOAD, id: "load-2", batch_id: null, batch_status: null, rows: null }]);
  return Response.json({
    batch_id: item,
    grain: null,
    rows: 1234,
    findings: [{ rule: "duplicate_key", severity: "blocking", count: 7 }],
    totals: null,
    created_at: at(-1),
  });
}

beforeEach(() => {
  localStorage.setItem("horizon.locale", "pt-BR");
  service = new FakeService();
  service.instead = (request) =>
    new URL(request.url).pathname.startsWith(ACCESSES) ? answer(request) : undefined;
  accesses = [];
  sent = [];
  looks = [];
  instead = undefined;
  settings = NOTHING_SAVED;
});

afterEach(() => {
  vi.useRealTimers();
  localStorage.clear();
  sessionStorage.clear();
});

const button = (id: keyof typeof ptBR) => screen.getByRole("button", { name: ptBR[id] });
const click = (id: keyof typeof ptBR) => {
  fireEvent.click(button(id));
};
const ask = async () => {
  await openConsole(`/tenants/${ACME}`, service);
  fireEvent.click(await screen.findByRole("button", { name: ptBR["support.ask"] }));
};

describe("asking for support access", () => {
  it("sends a reason and the hours, and says that nothing opens before the approval", async () => {
    await ask();
    expect(await axeViolations()).toEqual([]);
    fireEvent.change(screen.getByLabelText(ptBR["support.reason"]), {
      target: { value: "  curto " },
    });
    click("support.send");
    expect(screen.getByLabelText(ptBR["support.reason"])).toBeInvalid();
    expect(sent).toEqual([]);
    await waitFor(() => {
      expect(button("support.send")).toHaveAttribute("aria-disabled", "false"); // it takes another try
    });

    fireEvent.change(screen.getByLabelText(ptBR["support.reason"]), {
      target: { value: ` ${REASON} ` },
    });
    fireEvent.change(screen.getByLabelText(ptBR["support.hours"]), { target: { value: "3" } });
    click("support.send");
    const done = await screen.findByText(ptBR["support.done.asked"]);
    await waitFor(() => {
      expect(done).toHaveFocus();
    });
    expect(sent).toEqual([{ reason: REASON, hours: 3 }]);
    expect(await screen.findByText(ptBR["support.state.waiting"])).toBeInTheDocument();
    expect(screen.queryByRole("link", { name: ptBR["support.look"] })).toBeNull();
    expect(screen.queryByRole("button", { name: ptBR["support.ask"] })).toBeNull(); // one at a time
    expect(looks).toEqual([]);
  });

  it("keeps what was typed when the service refuses, and reads the list again", async () => {
    await ask();
    fireEvent.change(screen.getByLabelText(ptBR["support.reason"]), { target: { value: REASON } });
    instead = (request) =>
      request.method === "POST" ? problem(409, "support_access_exists") : undefined;
    accesses = [access()]; // asked for in another window
    click("support.send");
    expect(await screen.findByRole("alert")).toHaveTextContent(
      ptBR["support.error.support_access_exists"],
    );
    expect(screen.getByLabelText(ptBR["support.reason"])).toHaveValue(REASON);
    expect(await screen.findByText(ptBR["support.state.waiting"])).toBeInTheDocument();
  });

  it("offers what is the reader's own only, and takes a request back", async () => {
    accesses = [
      access({ id: "a-3", mine: false, requested_by: "colleague", ...OPEN }),
      access({ id: "a-1" }),
      access({
        id: "a-0",
        ...OPEN,
        state: "ended",
        ended_at: at(-5),
        ended_by: "tenant",
        reads: 4,
      }),
    ];
    await openConsole(`/tenants/${ACME}`, service);
    expect(await screen.findByText(/^Pedido em .* por colleague/)).toBeInTheDocument();
    expect(screen.queryByRole("link", { name: ptBR["support.look"] })).toBeNull();
    expect(screen.getByText(/Encerrado pelo cliente em .* 4 consultas\./)).toBeInTheDocument();
    expect(await axeViolations()).toEqual([]);
    click("support.withdraw"); // the one there is
    expect(await screen.findByText(ptBR["support.done.ended"])).toBeInTheDocument();
    expect(sent).toEqual(["end a-1"]);
  });

  it("asks nothing of a tenant that is not active", async () => {
    service.tenants = service.tenants.map((tenant) => ({ ...tenant, status: "closing" }));
    await openConsole(`/tenants/${ACME}`, service);
    expect(await screen.findByText(ptBR["support.error.tenant_not_active"])).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: ptBR["support.ask"] })).toBeNull();
  });
});

describe("looking at a tenant's data", () => {
  it("reads only what is opened, once each", async () => {
    accesses = [access(OPEN)];
    await openConsole(LOOK, service);
    await screen.findByText(/Tudo o que você abre fica na auditoria/);
    expect(looks).toEqual([]);

    click("support.runs");
    const run = (await screen.findByRole("rowheader", { name: "run-1" })).closest("tr");
    expect(run).toHaveTextContent("Falhou (history_too_short)");
    fireEvent.click(within(run as HTMLElement).getByRole("button"));
    expect(await screen.findByText(/"season_length": 52/)).toBeInTheDocument();
    expect(await axeViolations()).toEqual([]);
    expect(looks).toEqual(["forecast-runs", "forecast-runs/run-1"]);

    click("support.loads");
    const load = (await screen.findByRole("rowheader", { name: "load-1" })).closest("tr");
    expect(load).toHaveTextContent("vendas.csv");
    expect(load).toHaveTextContent(ptBR["support.status.quarantined"]);
    expect(screen.queryByText(/season_length/)).toBeNull();
    const without = screen.getByRole("rowheader", { name: "load-2" }).closest("tr");
    expect(within(without as HTMLElement).queryByRole("button")).toBeNull(); // never checked
    fireEvent.click(within(load as HTMLElement).getByRole("button"));
    expect(await screen.findByText(/duplicate_key/)).toBeInTheDocument();
    expect(await axeViolations()).toEqual([]);
    expect(looks.slice(2)).toEqual(["data-loads", "quality-reports/batch-1"]);
  });

  it("reads each new section only when it is opened", async () => {
    accesses = [access(OPEN)];
    await openConsole(LOOK, service);
    for (const [section, row, what, ...shown] of [
      ["support.plans", "plan-1", "plan-versions", "Plano de janeiro", "default, v3", "Em revisão"],
      [
        ...(["support.schedules", "default", "forecast-schedules"] as const),
        "Toda semana, segunda-feira, às 06:00 (America/Sao_Paulo)",
      ],
      ["support.agents", "agent-1", "agents", "Fábrica 1", "0.4.0"],
      ["support.webhooks", "webhook-1", "webhooks", "hooks.example.com"],
      ["support.deliveries", "delivery-1", "webhook-deliveries", "Falhou (http_status)", "503"],
      [
        ...(["support.mappings", "mapping-1", "source-mappings"] as const),
        "1 / 2",
        "source_failed 18456",
      ],
    ] as const) {
      looks = [];
      fireEvent.click(await screen.findByRole("button", { name: ptBR[section] }));
      const found = (await screen.findByRole("rowheader", { name: row })).closest("tr");
      for (const text of shown) expect(found).toHaveTextContent(text);
      expect(looks).toEqual([what]);
      expect(await axeViolations()).toEqual([]);
    }

    click("support.versions");
    expect(await screen.findByText(/"values": 3/)).toBeInTheDocument();
    expect(screen.getByText(ptBR["support.versionsHint"])).toBeInTheDocument();
    expect(looks).toEqual(["source-mappings", "source-mappings/mapping-1/versions"]);
    expect(await axeViolations()).toEqual([]);
  });

  it("says which settings the tenant never saved", async () => {
    accesses = [access(OPEN)];
    await openConsole(LOOK, service);
    fireEvent.click(await screen.findByRole("button", { name: ptBR["support.tenantSettings"] }));
    expect(await screen.findAllByText(ptBR["support.tenant.standard"])).toHaveLength(6);

    settings = {
      ...NOTHING_SAVED,
      lead_time_days: 12,
      lead_time_deviation_days: 3,
      inventory_changed_at: at(-1),
      a_share: 0.7,
      b_share: 0.9,
      service_levels: { AX: 0.98 },
    };
    click("support.runs");
    click("support.tenantSettings");
    expect(await screen.findByText(/12 dias ± 3 dias/)).toHaveTextContent("salvo em");
    expect(screen.getByText("0,7 · 0,9")).toBeInTheDocument();
    expect(screen.getByText(/"AX": 0.98/)).toBeInTheDocument();
    expect(await axeViolations()).toEqual([]);
  });

  it("offers only what an earlier approval covers, and says why", async () => {
    accesses = [access({ ...OPEN, list_version: 1 })];
    await openConsole(LOOK, service);
    expect(await screen.findByText(ptBR["support.earlierList"])).toBeInTheDocument();
    expect(button("support.runs")).toBeInTheDocument();
    expect(button("support.loads")).toBeInTheDocument();
    for (const id of ["support.plans", "support.tenantSettings", "support.deliveries"] as const)
      expect(screen.queryByRole("button", { name: ptBR[id] })).toBeNull();
    expect(looks).toEqual([]);
  });

  /** Opens the page and its runs with a clock that the test moves. */
  async function withRuns() {
    vi.useFakeTimers({
      shouldAdvanceTime: true,
      toFake: ["setInterval", "clearInterval", "setTimeout", "clearTimeout"],
    });
    accesses = [access(OPEN)];
    await openConsole(LOOK, service);
    fireEvent.click(await screen.findByRole("button", { name: ptBR["support.runs"] }));
    await screen.findByRole("rowheader", { name: "run-1" });
  }
  const pass = () => act(() => vi.advanceTimersByTimeAsync(ASK_MS));

  it("clears what it shows when the access ends", async () => {
    await withRuns();
    await pass();
    expect(screen.getByRole("rowheader", { name: "run-1" })).toBeInTheDocument();
    expect(looks).toEqual(["forecast-runs"]); // asking how the access is reads nothing

    accesses = [access({ ...OPEN, state: "ended", ended_at: at(0), ended_by: "tenant" })];
    await pass();
    expect(await screen.findByText(ptBR["support.notOpen"])).toBeInTheDocument();
    expect(screen.queryByRole("rowheader", { name: "run-1" })).toBeNull();
    expect(screen.queryByRole("button", { name: ptBR["support.runs"] })).toBeNull();
  });

  it("clears what it shows when it cannot tell whether the access is open", async () => {
    await withRuns();
    instead = () => Promise.reject(new TypeError("fetch failed"));
    await pass();
    expect(await screen.findByText(ptBR["error.unreachable"])).toBeInTheDocument();
    expect(screen.queryByRole("rowheader", { name: "run-1" })).toBeNull();

    // Back again, it reads nothing by itself: that would be an entry in the customer's log that nobody asked for.
    instead = undefined;
    await pass();
    expect(await screen.findByRole("button", { name: ptBR["support.runs"] })).toBeInTheDocument();
    expect(screen.queryByRole("rowheader")).toBeNull();
    expect(looks).toEqual(["forecast-runs"]);
  });

  it("clears what it shows when no answer comes", async () => {
    await withRuns();
    instead = () => new Promise(() => undefined);
    await pass();
    expect(screen.getByRole("rowheader", { name: "run-1" })).toBeInTheDocument();
    await act(() => vi.advanceTimersByTimeAsync(ANSWER_MS));
    expect(await screen.findByText(ptBR["error.unreachable"])).toBeInTheDocument();
    expect(screen.queryByRole("rowheader")).toBeNull();
  });

  it("does not open again for an old answer that arrives late", async () => {
    await withRuns();
    let late: (response: Response) => void = () => undefined;
    instead = () =>
      new Promise((resolve) => {
        late = resolve;
      });
    await pass();
    const old = access(OPEN);
    instead = undefined;
    accesses = [access({ ...OPEN, state: "ended", ended_at: at(0), ended_by: "tenant" })];
    click("support.loads"); // refused, so it asks at once how the access is
    expect(await screen.findByText(ptBR["support.notOpen"])).toBeInTheDocument();
    await act(async () => {
      late(Response.json(old));
      await vi.advanceTimersByTimeAsync(100);
    });
    expect(screen.getByText(ptBR["support.notOpen"])).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: ptBR["support.runs"] })).toBeNull();
  });

  it("clears what it shows when the tenant is being closed", async () => {
    await withRuns();
    instead = (request) =>
      request.url.includes("data-loads") ? problem(409, "tenant_not_active") : undefined;
    click("support.loads");
    await waitFor(() => {
      expect(screen.queryByRole("button", { name: ptBR["support.loads"] })).toBeNull();
    });
    expect(screen.getByText(ptBR["support.error.tenant_not_active"])).toBeInTheDocument();
    expect(screen.queryByRole("rowheader")).toBeNull();
  });

  it("clears what it shows at a look that is refused", async () => {
    await withRuns();
    accesses = [access({ ...OPEN, state: "ended", ended_at: at(0), ended_by: "time" })];
    click("support.loads");
    expect(await screen.findByText(ptBR["support.notOpen"])).toBeInTheDocument();
    expect(screen.queryByRole("rowheader")).toBeNull();
  });

  it("ends the access and shows nothing more", async () => {
    await withRuns();
    click("support.end");
    expect(await screen.findByText(ptBR["support.notOpen"])).toBeInTheDocument();
    expect(sent).toEqual(["end a-1"]);
    expect(screen.queryByRole("rowheader")).toBeNull();
  });

  it("shows nothing of a colleague's access, and asks nothing", async () => {
    accesses = [access({ ...OPEN, mine: false, requested_by: "colleague" })];
    await openConsole(LOOK, service);
    expect(
      await screen.findByText(ptBR["support.error.support_access_not_found"]),
    ).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: ptBR["support.runs"] })).toBeNull();
    expect(looks).toEqual([]);
  });
});
