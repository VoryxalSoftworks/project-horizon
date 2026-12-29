import { ApiError } from "@horizon/web-kit/lib";

import { getChange, type MemberChange } from "./api";
import { pause } from "./pause";

/** How often a change under way is read, and for how many times: about a minute. */
export const READ_MS = 1000;
export const READS = 60;

/** Asking again gets the same answer. Any other failure, such as a busy server's, may pass. */
const FINAL = new Set(["member_change_not_found", "forbidden", "unauthenticated"]);

/** How a change ended; undefined while it still runs after every read, or once `signal` aborts. */
export async function outcomeOf(
  changeId: string,
  signal: AbortSignal,
): Promise<MemberChange | undefined> {
  for (let read = 0; read < READS; read += 1) {
    await pause(READ_MS, signal);
    if (signal.aborted) return undefined;
    try {
      const change = await getChange(changeId);
      if (change.status !== "running") return change;
    } catch (error) {
      if (!(error instanceof ApiError) || FINAL.has(error.code)) throw error;
    }
  }
  return undefined;
}
