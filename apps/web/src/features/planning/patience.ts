import { ApiError } from "@horizon/web-kit/lib";

/** While a plan is prepared for its first opening: how often it is asked for again, and for how many times. */
export const PREPARING_MS = 3000;
export const PREPARING_LIMIT = 100; // five minutes
/** Failures that pass, with how long to wait and how many times in all. A request that waits keeps its place, so a view
 * with many open rows goes at the pace the API allows. */
const PASSING: Record<string, { wait: number; tries: number } | undefined> = {
  grid_not_ready: { wait: PREPARING_MS, tries: PREPARING_LIMIT },
  rate_limited: { wait: 5000, tries: 24 },
  serving_busy: { wait: 2000, tries: 5 },
};
/** Failures that pass too, once the plan is known to be on its way. */
const PASSING_WHILE_PREPARING = new Set(["unreachable", "serving_busy", "workflows_unavailable"]);
function passingOf(code: string, preparing: boolean) {
  const known = preparing && PASSING_WHILE_PREPARING.has(code) ? "grid_not_ready" : code;
  return PASSING[known];
}

export const codeOf = (error: unknown): string =>
  error instanceof ApiError ? error.code : "unexpected";

const wait = (ms: number) => new Promise((resolve) => setTimeout(resolve, ms));

/** The answer of `ask`, asked again after a failure that passes, for as long as it is `wanted`. `onPreparing`: the plan
 * is being prepared, so the answer takes a while. */
export async function patiently<T>(
  ask: () => Promise<T>,
  wanted: () => boolean,
  onPreparing?: () => void,
): Promise<T> {
  let preparing = false;
  for (let tries = 1; ; tries += 1) {
    try {
      return await ask();
    } catch (error) {
      const code = codeOf(error);
      preparing ||= code === "grid_not_ready";
      const passing = passingOf(code, preparing);
      if (passing === undefined || tries >= passing.tries || !wanted()) throw error;
      if (preparing) onPreparing?.();
      await wait(passing.wait);
      if (!wanted()) throw error;
    }
  }
}
