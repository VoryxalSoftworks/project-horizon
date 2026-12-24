/** Synthetic plans and an API that answers `grid:query` as the backend does: rows by code, the one without a node last,
 * two weeks of values. */
import type { components } from "@horizon/api-client-ts";

import type { Plan } from "./api";

export const PLAN_ID = "01a2a8bc-0000-7000-8000-000000000001";

export const plan: Plan = {
  id: PLAN_ID,
  scope: "default",
  version: 3,
  name: "Janeiro",
  run_id: "01a2a8bc-0000-7000-8000-000000000002",
  hierarchies: { product: 4, location: 1 },
  status: "draft",
  created_at: "2026-12-24T12:00:00Z",
  created_by: "user-1",
  submitted_at: null,
  submitted_by: null,
  published_at: null,
  published_by: null,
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
    periods: query.bucket === "month" ? ["2027-01-01"] : ["2027-01-04", "2027-01-11"],
    rows: all.slice(start, end).map(([code, name], place) => ({
      code,
      name,
      series: 12,
      values: query.bucket === "month" ? [3001] : [1500.4 + place, 0.05],
    })),
    next_cursor: end < all.length ? String(end) : null,
  };
}

/** The plan's own answers; undefined for a path that is not of a plan. */
export function planApi(path: string): Response | undefined {
  if (path === "/api/v1/plan-versions") return Response.json({ items: [plan], next_cursor: null });
  if (path === `/api/v1/plan-versions/${PLAN_ID}`) return Response.json(plan);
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
