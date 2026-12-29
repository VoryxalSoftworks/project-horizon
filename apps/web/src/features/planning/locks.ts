/** The locks of a plan (05-planning-engine §5.6): the calls behind the screens, and what a cell of the grid has of
 * them. */
import type { components } from "@horizon/api-client-ts";
import { ApiError, body } from "@horizon/web-kit/lib";

import { api } from "../../api/client";
import { pageOf } from "./api";
import type { Cell, Edit } from "./edits";
import type { Path, View } from "./view";

export type GridLocks = components["schemas"]["GridLocksOut"];
export type LockRow = components["schemas"]["LockRowOut"];

/** More than a version can have in force: one request has them all. */
const ALL = 200;

/** The locks in force, the newest first. */
export async function listLocks(planId: string): Promise<Edit[]> {
  const { items } = await body(
    api.GET("/v1/plan-versions/{plan_version_id}/locks", {
      params: { path: { plan_version_id: planId }, query: { limit: ALL } },
    }),
  );
  return items;
}

/** The locks in force that hold any of these cells, whatever the cells they were made on, the newest first. */
export async function queryLocks(planId: string, cell: Cell): Promise<Edit[]> {
  const { items } = await body(
    api.POST("/v1/plan-versions/{plan_version_id}/locks:query", {
      params: { path: { plan_version_id: planId } },
      body: cell,
    }),
  );
  return items;
}

/** The locks of the rows that `readRows` gives for the same page. */
export function readLocks(
  planId: string,
  view: View,
  path: Path,
  cursor?: string,
): Promise<GridLocks> {
  return body(
    api.POST("/v1/plan-versions/{plan_version_id}/grid:locks", {
      params: { path: { plan_version_id: planId } },
      body: pageOf(view, path, cursor),
    }),
  );
}

/** The locked series of a cell that has any. */
export interface Mark {
  /** All of them, in the whole of the column's period. */
  whole: boolean;
  locked: number;
  /** Others, locked in a part of the period. */
  partly: number;
  series: number;
}

/** Whether what is known of a cell's locks is the newest: a cell without a mark is only then not locked. */
export type Known = "known" | "reading" | "failed";

export interface CellLock {
  mark?: Mark;
  known: Known;
}

/** What a cell has of the locks; undefined for none. `row`: undefined when no series of it is locked. */
export function markOf(row: LockRow | undefined, place: number, series: number): Mark | undefined {
  const locked = row?.locked[place] ?? 0;
  const partly = row?.partly[place] ?? 0;
  if (locked + partly === 0) return undefined;
  return { whole: locked >= series, locked, partly, series };
}

/** Locks a cell of the grid, or a row in all the periods that it shows. Sent again with the same key and
 * the same reason, it is one lock. `baseSeq`: the `seq` of the numbers seen. */
export function lockCells(
  planId: string,
  cell: Cell,
  baseSeq: number,
  reason: string,
  key: string,
): Promise<Edit> {
  return body(
    api.POST("/v1/plan-versions/{plan_version_id}/locks", {
      params: { path: { plan_version_id: planId }, header: { "Idempotency-Key": key } },
      body: { ...cell, base_seq: baseSeq, reason },
    }),
  );
}

export function unlockCells(
  planId: string,
  id: string,
  reason: string,
  key: string,
): Promise<Edit> {
  return body(
    api.POST("/v1/plan-versions/{plan_version_id}/locks/{lock_id}:unlock", {
      params: {
        path: { plan_version_id: planId, lock_id: id },
        header: { "Idempotency-Key": key },
      },
      body: { reason },
    }),
  );
}

/** What a lock was refused for, when the numbers changed since they were seen: the total now, with the edits up to
 * `seq`, and the edits in between. */
export interface Changed {
  current: number;
  seq: number;
  adjustments: Edit[];
}

export function changedOf(error: unknown): Changed | undefined {
  if (!(error instanceof ApiError) || error.code !== "adjustment_stale") return undefined;
  return error.problem as Changed | undefined;
}

const WEEK_MS = 7 * 86_400_000;
/** Whether two days are in the order given, and less than a week apart. */
const isNear = (day: string, later: string) => {
  const apart = Date.parse(later) - Date.parse(day);
  return apart >= 0 && apart < WEEK_MS;
};

const scopeKey = (scope: Edit["scope"] | Cell["scope"]) =>
  JSON.stringify(
    scope
      .map(({ hierarchy, level, codes }) => [hierarchy, level, ...codes.map(String).sort()])
      .sort((one, other) => (String(one) < String(other) ? -1 : 1)),
  );

/** The lock that has exactly these cells; undefined when there is none, or when the page cannot tell. `periods`: the
 * days that the cells go from and to; `own`: they are starts of the forecast's own periods, as those of a lock are.
 * Of longer ones only the days are known: there, one lock that goes from their first week to their last has them all
 * when they are `whole`. */
export function lockOn(
  locks: readonly Edit[],
  { scope, demand_type: demand }: Cell,
  periods: { first: string; last: string; own: boolean; whole: boolean },
): Edit | undefined {
  const key = scopeKey(scope);
  const { first, last, own, whole } = periods;
  const found = locks.filter(
    (lock) =>
      scopeKey(lock.scope) === key &&
      (demand === undefined || lock.demand_type === demand) &&
      (own
        ? lock.first === first && lock.last === last
        : whole && isNear(first, lock.first) && isNear(lock.last, last)),
  );
  return own || found.length === 1 ? found[0] : undefined;
}
