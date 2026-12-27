/** The locks of a plan (05-planning-engine §5.6): the calls behind the screens, and what a cell of the grid has of
 * them. */
import type { components } from "@horizon/api-client-ts";

import { api } from "../../api/client";
import { body } from "../../lib/apiError";
import { pageOf } from "./api";
import type { Edit } from "./edits";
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
