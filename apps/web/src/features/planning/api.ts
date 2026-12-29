/** The planning screens' calls, through the client generated from `api/openapi.yaml`. Each returns the body or throws
 * an `ApiError` with the problem's `code`. */
import type { components } from "@horizon/api-client-ts";
import { body, type Page } from "@horizon/web-kit/lib";

import { api } from "../../api/client";
import {
  HIERARCHIES,
  rowsOf,
  type DemandType,
  type Hierarchy,
  type Levels,
  type Path,
  type View,
} from "./view";

export type Plan = components["schemas"]["PlanVersionOut"];
export type Grid = components["schemas"]["GridOut"];
export type GridRow = components["schemas"]["GridRowOut"];
/** Without `levels`, which no screen shows. */
export type GridRanges = Omit<components["schemas"]["GridRangesOut"], "levels">;
export type RangeRow = components["schemas"]["RangeRowOut"];
type GridQuery = components["schemas"]["GridQueryIn"];

const PAGE = 50;
/** Rows of one node per request: the most the API gives. */
const ROWS = 200;

export function listPlans(cursor?: string): Promise<Page<Plan>> {
  return body(api.GET("/v1/plan-versions", { params: { query: { limit: PAGE, cursor } } }));
}

/** The demand types that a plan says it has; null before it was opened, and from an API that does not say them yet,
 * while a new version is deployed. */
export function typesOf(plan: Partial<Pick<Plan, "demand_types">>): DemandType[] | null {
  return plan.demand_types ?? null;
}

/** The demand types of a plan, read again. */
export async function readDemandTypes(planId: string): Promise<DemandType[] | null> {
  const plan = await body(
    api.GET("/v1/plan-versions/{plan_version_id}", {
      params: { path: { plan_version_id: planId } },
    }),
  );
  return typesOf(plan);
}

/** A plan version, and the levels of the hierarchies it was made with. */
export async function getPlan(planId: string): Promise<{ plan: Plan; levels: Levels }> {
  const plan = await body(
    api.GET("/v1/plan-versions/{plan_version_id}", {
      params: { path: { plan_version_id: planId } },
    }),
  );
  const found = await Promise.all(
    HIERARCHIES.map((hierarchy) => levelsOf(hierarchy, plan.hierarchies[hierarchy])),
  );
  return {
    plan,
    levels: Object.fromEntries(HIERARCHIES.map((name, place) => [name, found[place]])) as Levels,
  };
}

async function levelsOf(hierarchy: Hierarchy, version: number | undefined) {
  if (version === undefined) return [{ level: 1 }]; // no tree: only the members themselves
  const { levels } = await body(
    api.GET("/v1/hierarchies/{hierarchy}/versions/{version}", {
      params: { path: { hierarchy, version } },
    }),
  );
  return levels;
}

function ask(planId: string, query: GridQuery): Promise<Grid> {
  return body(
    api.POST("/v1/plan-versions/{plan_version_id}/grid:query", {
      params: { path: { plan_version_id: planId } },
      body: query,
    }),
  );
}

/** The request of one page of rows, for their numbers and for all that goes with them. */
export function pageOf(view: View, path: Path, cursor?: string): GridQuery {
  return {
    rows: view.rows,
    parents: path,
    filters: Object.entries(view.filters).flatMap(([name, codes]) =>
      rowsOf(name).map((level) => ({ ...level, codes })),
    ),
    bucket: view.bucket,
    first: view.first,
    last: view.last,
    demand_type: view.type,
    limit: ROWS,
    cursor,
  };
}

/** One page of the rows inside `path`; inside nothing, the first level's. */
export function readRows(planId: string, view: View, path: Path, cursor?: string): Promise<Grid> {
  return ask(planId, pageOf(view, path, cursor));
}

/** The ranges of the rows that `readRows` gives for the same page. */
export function readRanges(
  planId: string,
  view: View,
  path: Path,
  cursor?: string,
): Promise<GridRanges> {
  return body(
    api.POST("/v1/plan-versions/{plan_version_id}/grid:ranges", {
      params: { path: { plan_version_id: planId } },
      body: pageOf(view, path, cursor),
    }),
  );
}

/** The first members or nodes of a level that the plan has, to choose a filter from. */
export async function readChoices(
  planId: string,
  level: string,
  type?: DemandType,
): Promise<GridRow[]> {
  const { rows } = await ask(planId, {
    rows: rowsOf(level),
    parents: [],
    filters: [],
    bucket: "quarter", // few columns, whatever the forecast's periods
    demand_type: type,
    limit: ROWS,
  });
  return rows;
}
