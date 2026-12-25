import type { components } from "@horizon/api-client-ts";

type Run = components["schemas"]["RunOut"];
type Placed = Pick<Run, "id" | "as_of" | "created_at">;

/** Whether `run` takes the place of `other` as their scope's published run (backend: domain/runs.py, `supersedes`):
 * it has a later first period or, with the same one, a later start. */
export function isLater(run: Placed, other: Placed): boolean {
  if (run.as_of !== other.as_of) return run.as_of > other.as_of;
  const [start, otherStart] = [Date.parse(run.created_at), Date.parse(other.created_at)];
  return start === otherStart ? run.id > other.id : start > otherStart;
}

/** The published run among one scope's runs. The API tells which were ever published, not which one is now. */
export function currentOf<T extends Run>(runs: readonly T[]): T | undefined {
  return runs
    .filter((run) => run.published_at !== null)
    .reduce<T | undefined>(
      (best, run) => (best === undefined || isLater(run, best) ? run : best),
      undefined,
    );
}
