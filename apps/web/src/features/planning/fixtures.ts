/** Synthetic plans and an API that answers `grid:query` as the backend does: rows by code, the one without a node last,
 * two weeks of values. */
import type { components } from "@horizon/api-client-ts";

import type { Plan } from "./api";
import type { ValueAdded } from "./valueAdded";

export const PLAN_ID = "01a2a8bc-0000-7000-8000-000000000001";

export const plan: Plan = {
  id: PLAN_ID,
  scope: "default",
  version: 3,
  name: "Janeiro",
  run_id: "01a2a8bc-0000-7000-8000-000000000002",
  based_on: null,
  hierarchies: { product: 4, location: 1 },
  demand_types: [],
  status: "draft",
  created_at: "2026-12-24T12:00:00Z",
  created_by: "user-1",
  submitted_at: null,
  submitted_by: null,
  published_at: null,
  published_by: null,
  freezes_at: null,
  superseded_at: null,
  frozen_at: null,
  frozen_by: null,
};

const LEVELS: Record<string, { level: number; name: string }[]> = {
  product: [
    { level: 1, name: "SKU" },
    { level: 2, name: "Família" },
    { level: 3, name: "Categoria" },
  ],
  location: [
    { level: 1, name: "Loja" },
    { level: 2, name: "Estado" },
  ],
};

const PERIODS: Record<string, string[] | undefined> = {
  own: ["2027-01-04", "2027-01-11"],
  week: ["2027-01-04", "2027-01-11"],
  month: ["2027-01-01"],
  quarter: ["2027-01-01"],
};
/** The statuses of the API's refusals. */
export const STATUS: Record<string, number | undefined> = {
  invalid_grid_query: 422,
  demand_type_required: 422,
  rate_limited: 429,
  serving_busy: 503,
  serving_unavailable: 503,
  unreachable: 502,
};

export type GridQuery = components["schemas"]["GridQueryIn"];

const NAMES: Record<string, [string | null, string | null][]> = {
  "product.3": [
    ["BEB", "Bebidas"],
    ["LIM", "Limpeza"],
    [null, null],
  ],
  "product.2": [
    ["REF", "Refrigerantes"],
    ["SUC", null],
  ],
  "product.1": [
    ["SKU-1", "Cola 2 L"],
    ["SKU-2", "Cola lata"],
  ],
  "customer.1": [
    ["C-1", "Cliente 1"],
    [null, null],
  ],
  "channel.1": Array.from({ length: 200 }, (_, place) => [`W-${String(place + 1)}`, null]),
  "location.2": [["SP", "São Paulo"]],
  "location.1": [["LOJA-1", "Loja 1"]],
};

/** The rows the API has inside `parents`: the next level's, one page of `pageSize` at a time. */
export function answer(query: GridQuery, pageSize = 200) {
  const level = query.rows[query.parents.length];
  const all = NAMES[level === undefined ? "" : `${level.hierarchy}.${String(level.level)}`] ?? [];
  const start = Number(query.cursor ?? 0);
  const end = start + pageSize;
  return {
    measure: "statistical",
    demand_type: query.demand_type ?? null,
    periods: PERIODS[query.bucket ?? "own"] ?? [],
    rows: all.slice(start, end).map(([code, name], place) => {
      const values =
        query.bucket === "month" || query.bucket === "quarter" ? [3001] : [1500.4 + place, 0.05];
      return { code, name, series: 12, values, consensus: values };
    }),
    next_cursor: end < all.length ? String(end) : null,
    seq: 0,
    pending: false,
  };
}

/** The value added of a plan that was not compared yet. */
export const uncompared: ValueAdded = {
  plan_version_id: PLAN_ID,
  plan_status: "frozen",
  hierarchy: null,
  level: null,
  demand_type: null,
  measured_at: null,
  awaits: null,
  expected_from: null,
  snapshot_version: null,
  final: false,
  periods: [],
  sold: [],
  compared: [],
  missing: [],
  censored: [],
  forecast_error: null,
  plan_error: null,
  added: null,
  adjusters: [],
};

/** The plan's own answers; undefined for a path that is not of a plan. */
export function planApi(path: string, made = plan): Response | undefined {
  if (path === "/api/v1/plan-versions") return Response.json({ items: [made], next_cursor: null });
  if (path === `/api/v1/plan-versions/${PLAN_ID}`) return Response.json(made);
  if (/^\/api\/v1\/plan-versions\/[^/]+\/locks$/.test(path))
    return Response.json({ items: [], next_cursor: null });
  if (path.endsWith("/demand-review"))
    return Response.json({ code: "demand_review_not_found" }, { status: 404 });
  if (path.endsWith("/fva")) return Response.json(uncompared);
  if (path.endsWith("/grid:comments")) return Response.json({ periods: [], rows: [] });
  const hierarchy = /^\/api\/v1\/hierarchies\/(\w+)\/versions\/(\d+)$/.exec(path);
  if (hierarchy === null) return undefined;
  const [, name = "", version] = hierarchy;
  return Response.json({
    hierarchy: name,
    version: Number(version),
    created_at: plan.created_at,
    levels: LEVELS[name],
  });
}

type GridRanges = components["schemas"]["GridRangesOut"];

/** The ranges of the rows that `answer` gives: a tenth around each number of the forecast. */
export function rangesOf(query: GridQuery, pageSize = 200): GridRanges {
  const { demand_type, periods, rows, next_cursor } = answer(query, pageSize);
  return {
    demand_type,
    unavailable: null,
    levels: [0.1, 0.9],
    periods,
    measured_periods: periods.length,
    rows: rows.map(({ code, series, values }) => ({
      code,
      series,
      measured_series: series,
      low: values.map((value) => value * 0.9),
      high: values.map((value) => value * 1.1),
    })),
    next_cursor,
  };
}
