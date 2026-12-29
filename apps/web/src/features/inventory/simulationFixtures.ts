/** Synthetic policy simulations, and an API that takes one at a time as the real one does. */
import { apiFor, meFixture } from "../../test/me";
import type { Run } from "./api";
import type {
  PolicyResult,
  Simulation,
  SimulationGroup,
  SimulationRequest,
  SimulationSummary,
} from "./simulations";

export const PLANNER = meFixture({ permissions: ["data.read", "inventory_policies.manage"] });
export const VIEWER = meFixture();

const idOf = (kind: string, number: number) =>
  `0197f2f4-0000-7000-8000-${kind}${String(number).padStart(12 - kind.length, "0")}`;
export const RUN = idOf("e", 1);
export const OLD_RUN = idOf("e", 99);

export function runOf(change: Partial<Run> = {}): Run {
  return {
    id: RUN,
    scope: "default",
    status: "completed",
    snapshot_id: idOf("a", 1),
    inventory_snapshot_id: null,
    as_of: "2026-12-28",
    horizon: 26,
    configuration_sha256: "0".repeat(64),
    compared_run_id: null,
    pins: [],
    created_at: "2026-12-28T08:00:00Z",
    finished_at: "2026-12-28T08:10:00Z",
    error_code: null,
    published_at: "2026-12-28T08:10:00Z",
    ...change,
  };
}

export function result(change: Partial<PolicyResult> = {}): PolicyResult {
  return {
    name: "current",
    cycle_service_level: 0.941,
    fill_rate: 0.97,
    average_inventory_value: 12_000.5,
    average_inventory_quantity: null,
    orders: 400,
    stockout_days: 90,
    against_current: null,
    ...change,
  };
}

const FASTER = result({
  name: "fornecedor rápido",
  cycle_service_level: 0.962,
  fill_rate: 0.97,
  average_inventory_value: 10_500.25,
  orders: 401,
  stockout_days: 60,
  against_current: {
    cycle_service_level: 0.021,
    fill_rate: 0,
    average_inventory_value: -1500.25,
    orders: 1,
    stockout_days: -30,
  },
});

export const groupOf = (change: Partial<SimulationGroup> = {}): SimulationGroup => ({
  segment: null,
  item_locations: 120,
  unpriced: 3,
  policies: [result(), FASTER],
  ...change,
});

const NO_COST = { fill_rate: null, average_inventory_value: null };

export function simulation(change: Partial<Simulation> = {}): Simulation {
  return {
    id: idOf("d", 1),
    run_id: RUN,
    scope: { segments: ["AX", "CZ"], location_code: "L1", item_code: null },
    policies: [
      {
        name: "fornecedor rápido",
        service_levels: { AX: 0.999 },
        lead_time_days: 3,
        lead_time_deviation_days: null,
        review_days: null,
      },
    ],
    status: "completed",
    error_code: null,
    created_at: "2026-12-29T10:00:00Z",
    created_by: "user-2",
    finished_at: "2026-12-29T10:05:00Z",
    skipped: { no_lead_time: 7, short_history: 2, a_newer_reason: 1, another_newer_reason: 2 },
    results: [
      groupOf(),
      groupOf({ segment: "AX", item_locations: 117, unpriced: 0 }),
      groupOf({
        segment: "CZ",
        item_locations: 3,
        unpriced: 3,
        policies: [
          result({ ...NO_COST, cycle_service_level: null }),
          {
            ...FASTER,
            ...NO_COST,
            cycle_service_level: null,
            against_current: { ...NO_COST, cycle_service_level: null, orders: 0, stockout_days: 0 },
          },
        ],
      }),
    ],
    ...change,
  };
}

export const RUNNING = {
  status: "running",
  finished_at: null,
  skipped: null,
  results: null,
} as const;

export const failedWith = (error_code: string) =>
  simulation({ status: "failed", error_code, skipped: null, results: null });

export interface Asked {
  body: SimulationRequest;
  key: string | null;
}

/** What a page of the fake's list has. */
export const PAGE = 50;

export class FakeSimulations {
  rows: Simulation[] = [];
  /** The runs that the list has, and those that are only read by their id. */
  runs: Run[] = [runOf()];
  older: Run[] = [];
  asked: Asked[] = [];
  /** How many times one simulation was read. */
  reads = 0;
  /** Answers the next request for a simulation instead of the API; or `lost`: it is made, and the answer is lost. */
  next?: Response | "lost";
  private readonly made = new Map<string, Simulation>();

  end(id: string, change: Partial<Simulation>) {
    this.rows = this.rows.map((row) => (row.id === id ? { ...row, ...change } : row));
  }

  answer(me = PLANNER) {
    return async (request: Request): Promise<Response> => {
      const { pathname, searchParams } = new URL(request.url);
      const path = pathname.replace("/api/v1", "");
      if (path === "/forecast-runs") return Response.json({ items: this.runs, next_cursor: null });
      const run = /^\/forecast-runs\/([^/]+)$/.exec(path)?.[1];
      if (run !== undefined) {
        const one = [...this.runs, ...this.older].find(({ id }) => id === run);
        return found(one && { ...one, accuracy: null, projected: false }, "run_not_found");
      }
      const id = /^\/policy-simulations\/(.+)$/.exec(path)?.[1];
      if (id !== undefined) {
        this.reads += 1;
        return found(
          this.rows.find((row) => row.id === id),
          "simulation_not_found",
        );
      }
      if (path !== "/policy-simulations") return apiFor(me)(request);
      if (request.method === "GET") return this.list(Number(searchParams.get("cursor") ?? 0));
      const body = (await request.clone().json()) as SimulationRequest;
      this.asked.push({ body, key: request.headers.get("Idempotency-Key") });
      const { next } = this;
      this.next = undefined;
      if (next instanceof Response) return next;
      const answer = this.make(this.asked.at(-1) as Asked, me.user_id);
      if (next === "lost") throw new TypeError("the answer was lost");
      return answer;
    };
  }

  private list(from: number): Response {
    const items = this.rows.slice(from, from + PAGE).map((row): SimulationSummary => ({
      id: row.id,
      run_id: row.run_id,
      scope: row.scope,
      policies: row.policies,
      status: row.status,
      error_code: row.error_code,
      created_at: row.created_at,
      created_by: row.created_by,
      finished_at: row.finished_at,
    }));
    const next = from + PAGE < this.rows.length ? String(from + PAGE) : null;
    return Response.json({ items, next_cursor: next });
  }

  private make({ body, key }: Asked, by: string): Response {
    const before = this.made.get(key ?? "");
    if (before !== undefined) return Response.json(before, { status: 202 });
    if (this.rows.some(({ status }) => status === "running"))
      return refusal(409, "simulation_running");
    const one = simulation({
      ...RUNNING,
      id: idOf("d", 100 + this.made.size),
      run_id: body.run_id,
      scope: body.scope ?? {},
      policies: body.policies,
      created_by: by,
    });
    this.made.set(key ?? "", one);
    this.rows = [one, ...this.rows];
    return Response.json(one, { status: 202 });
  }
}

export const refusal = (status: number, code: string) => Response.json({ code }, { status });

const found = (one: object | undefined, code: string) =>
  one === undefined ? refusal(404, code) : Response.json(one);
