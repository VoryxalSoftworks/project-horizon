/** Synthetic purchase suggestions, and an API that decides on them as the real one does: all, or none. */
import { apiFor, meFixture } from "../../test/me";
import type { Calculation, Release, Suggestion } from "./purchases";

export const PLANNER = meFixture({ permissions: ["data.read", "recommendations.manage"] });
const CALCULATION = "0197f2f4-0000-7000-8000-0000000000c1";

export function suggestion(change: Partial<Suggestion> = {}): Suggestion {
  return {
    id: `id-${change.item_code ?? "P1"}`,
    calculation_id: CALCULATION,
    kind: "purchase",
    state: "proposed",
    revision: 1,
    item_code: "P1",
    location_code: "L1",
    source_location_code: null,
    order_date: "2026-12-28",
    lead_time_days: 10,
    expected_receipt: "2027-01-07",
    quantity: 96,
    suggested_quantity: 96,
    requested_quantity: null,
    limited_by: null,
    need: 77.78,
    minimum_order_quantity: 50,
    lot_multiple: 24,
    position: 130,
    reorder_point: 137.78,
    order_up_to: 207.78,
    below_reorder_point: true,
    stockout_on: "2027-01-05",
    reason: null,
    decided_at: null,
    decided_by: null,
    release_id: null,
    ...change,
  };
}

export function calculation(change: Partial<Calculation> = {}): Calculation {
  return {
    id: CALCULATION,
    plan_version_id: "0197f2f4-0000-7000-8000-0000000000d1",
    run_id: "0197f2f4-0000-7000-8000-0000000000e1",
    edits_seq: 0,
    status: "completed",
    error_code: null,
    created_at: "2026-12-28T08:00:00Z",
    created_by: "user-2",
    finished_at: "2026-12-28T08:01:00Z",
    order_date: "2026-12-28",
    balance_day: "2026-12-27",
    proposed: 3,
    transfers: 0,
    network_version: null,
    skipped: {},
    ...change,
  };
}

export interface Sent {
  path: string;
  body: {
    recommendations?: { id: string; revision: number }[];
    reason?: Suggestion["reason"];
    quantity?: number;
    revision?: number;
    format?: string;
    automatic?: boolean;
  };
  key: string | null;
}

const SETTINGS = "/inventory/replenishment-settings";

/** What a page of the fake has. */
export const PAGE = 100;
const STATES = { accept: "accepted", reject: "rejected", reopen: "proposed" } as const;

export class FakePurchases {
  rows: Suggestion[] = [];
  calculations: Calculation[] = [calculation()];
  releases: Release[] = [];
  /** Whether calculations start by themselves. */
  automatic = true;
  /** Answers the reads of that instead of the API, while it is set. */
  settingsRefused?: Response;
  /** Every request but the reads, in order. */
  sent: Sent[] = [];
  /** The queries of the reads of the list. */
  asked: Record<string, string>[] = [];
  /** Answers instead of the API; or `lost`, which does what was asked and loses the answer. */
  next?: Response | "lost";
  /** What the answers to all but the reads wait for. */
  held?: Promise<void>;
  private readonly made = new Map<string, Release>();

  /** Keeps the answers back until the function that it gives is called. */
  hold(): () => void {
    let release = () => {};
    this.held = new Promise((resolve) => {
      release = resolve;
    });
    return () => {
      this.held = undefined;
      release();
    };
  }

  /** What another person did meanwhile. */
  elsewhere(item: string, change: Partial<Suggestion>) {
    this.rows = this.rows.map((row) =>
      row.item_code === item ? { ...row, revision: row.revision + 1, ...change } : row,
    );
  }

  answer(me = PLANNER) {
    return async (request: Request): Promise<Response> => {
      const { pathname, searchParams } = new URL(request.url);
      const path = pathname.replace("/api/v1", "");
      if (path === "/replenishment-calculations") return list(this.calculations);
      if (path === "/purchase-releases" && request.method === "GET") return list(this.releases);
      if (path === "/recommendations") return this.list(Object.fromEntries(searchParams));
      if (path === SETTINGS && request.method === "GET")
        return this.settingsRefused?.clone() ?? Response.json({ automatic: this.automatic });
      if (request.method === "GET") return apiFor(me)(request);
      this.sent.push({
        path,
        body: (await request.clone().json()) as Sent["body"],
        key: request.headers.get("Idempotency-Key"),
      });
      const { next } = this;
      this.next = undefined;
      const made =
        next instanceof Response ? next : this.write(this.sent.at(-1) as Sent, me.user_id);
      await this.held;
      if (next === "lost") throw new TypeError("the answer was lost");
      return made;
    };
  }

  private list(query: Record<string, string>): Response {
    this.asked.push(query);
    const found = this.rows.filter(
      (row) =>
        row.state === query.state &&
        (query.item_code ?? row.item_code) === row.item_code &&
        (query.location_code ?? row.location_code) === row.location_code,
    );
    const from = Number(query.cursor ?? 0);
    const next = from + PAGE < found.length ? String(from + PAGE) : null;
    return Response.json({ items: found.slice(from, from + PAGE), next_cursor: next });
  }

  private write({ path, body, key }: Sent, by: string): Response {
    if (path === SETTINGS) {
      this.automatic = body.automatic === true;
      return Response.json({ automatic: this.automatic });
    }
    const made = key === null ? undefined : this.made.get(key);
    if (made !== undefined)
      return Response.json(
        { ...made, left: 0 },
        { status: 201, headers: { "Idempotent-Replayed": "true" } },
      );
    const quantity = /^\/recommendations\/(.*)\/quantity$/.exec(path);
    const from = path === "/purchase-releases" || path.endsWith(":reopen") ? "decided" : "proposed";
    const given =
      quantity === null
        ? (body.recommendations ??
          this.rows.filter(({ state }) => state === "accepted").map((row) => row))
        : [{ id: quantity[1] ?? "", revision: body.revision ?? 0 }];
    const found = given.map(({ id }) => this.rows.find((row) => row.id === id));
    if (found.includes(undefined)) return refusal(404, "recommendation_not_found");
    const changed = (found as Suggestion[]).filter(
      (row, at) =>
        row.revision !== given[at]?.revision ||
        (from === "proposed"
          ? row.state !== "proposed"
          : !["accepted", "rejected"].includes(row.state)),
    );
    if (changed.length > 0)
      return refusal(409, "recommendation_changed", { recommendations: changed });
    const ids = new Set(given.map(({ id }) => id));
    const write = (change: Partial<Suggestion>) => {
      this.rows = this.rows.map((row) =>
        ids.has(row.id) ? { ...row, revision: row.revision + 1, ...change } : row,
      );
      return given.map(({ id }) => this.rows.find((row) => row.id === id) as Suggestion);
    };
    if (quantity !== null) return Response.json(write({ quantity: body.quantity })[0]);
    if (path === "/purchase-releases") {
      write({ state: "exported" });
      const release = {
        id: `release-${String(this.made.size + 1)}`,
        created_at: "2026-12-28T12:00:00Z",
        created_by: by,
        lines: ids.size,
      };
      this.made.set(key ?? "", release);
      this.releases = [release, ...this.releases];
      const left = this.rows.filter(({ state }) => state === "accepted").length;
      return Response.json({ ...release, left }, { status: 201 });
    }
    const how = path.split(":")[1] as keyof typeof STATES;
    const decided = how === "reopen" ? null : by;
    return Response.json({
      recommendations: write({
        state: STATES[how],
        reason: body.reason ?? null,
        decided_by: decided,
        decided_at: decided === null ? null : "2026-12-28T11:00:00Z",
      }),
    });
  }
}

export const refusal = (status: number, code: string, more: object = {}) =>
  Response.json({ code, ...more }, { status });

const list = (items: object[]) => Response.json({ items, next_cursor: null });
