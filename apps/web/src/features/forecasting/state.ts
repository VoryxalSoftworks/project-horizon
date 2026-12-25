import { currentOf, isLater } from "../../lib/runs";
import type { Run } from "./api";

export type RunState =
  "running" | "publishing" | "published" | "unpublished" | "failed" | "cancelled";

/** A completed run is published within the time its series take to load (backend: core/workflows/projection_queue.py)
 * and half an hour more (run_input.py), or not at all. */
const PUBLISHED_WITHIN = 90 * 60_000;

/** Where a run is, among the others of the list. */
export function stateOf(run: Run, runs: readonly Run[], now: number): RunState {
  if (run.status === "running") return "running";
  if (run.status === "failed") return "failed";
  if (run.status !== "completed") return "cancelled";
  if (run.published_at !== null) return "published";
  const current = currentOf(runs.filter(({ scope }) => scope === run.scope));
  if (current !== undefined && isLater(current, run)) return "unpublished"; // it never takes the place of a later one
  const finished = Date.parse(run.finished_at ?? run.created_at);
  return now - finished < PUBLISHED_WITHIN ? "publishing" : "unpublished";
}

/** Whether the state changes by itself. */
export const isUnsettled = (state: RunState) => state === "running" || state === "publishing";
