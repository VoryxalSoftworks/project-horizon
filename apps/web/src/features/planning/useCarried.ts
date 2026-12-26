import { useEffect, useRef, useState } from "react";

import { ApiError } from "../../lib/apiError";
import { usePages, type Pages } from "../../lib/usePages";
import { listCarried, type CarriedEdit } from "./edits";
import { FOLLOW_MS } from "./useEdits";

/** While the edits are being applied: how often the report is asked for, at first and later. Each time the API also
 * starts them again if what applies them was lost, so it is not asked more often. */
export const REPORT_MS = 3000;
const OFTEN_FOR_MS = 30_000;
const SELDOM_MS = 10_000;

/** Failures that say that edits wait: the second, that they could not be started again now. */
const WAITING = new Set(["adjustments_pending", "workflows_unavailable"]);
/** Failures that may pass: tried again without a word while edits wait, and a few times before that is known. */
const PASSING = new Set([
  "unreachable",
  "unexpected",
  "internal_error",
  "rate_limited",
  "serving_busy",
]);
const TRIES = 3;
/** The code of a report that was given up after `FOLLOW_MS`. */
const STOPPED = "still_waiting";

export interface Carried {
  /** The edits to look at again, once all that came from the earlier version have ended. */
  pages: Pages<CarriedEdit>;
  /** Some of them are still being applied, as far as is known. */
  carrying: boolean;
  /** The person saw the report awaited, or asked for it again: how that ends is said. */
  waited: boolean;
  /** They took so long that the report is not asked for on its own any more. */
  stopped: boolean;
  /** Asks for the report again. */
  look: () => void;
}

const wait = (ms: number) => new Promise((resolve) => setTimeout(resolve, ms));

/** The report on the edits that a version has from an earlier one. `isCopy`: whether it was made from one. `pending`:
 * the grid's numbers do not have all of the plan's edits. */
export function useCarried(planId: string, isCopy: boolean, pending: boolean): Carried {
  const [asks, setAsks] = useState(0);
  const [waited, setWaited] = useState(false);
  /** The asking under way: a newer one, or leaving the page, ends the one before. */
  const running = useRef(0);
  useEffect(
    () => () => {
      running.current += 1;
    },
    [],
  );

  const firstPage = async () => {
    const mine = (running.current += 1);
    const since = Date.now();
    let seen = waited;
    for (let tries = 1; ; tries += 1) {
      if (!document.hidden || !seen)
        try {
          return await listCarried(planId);
        } catch (error) {
          const code = error instanceof ApiError ? error.code : "unexpected";
          if (WAITING.has(code)) {
            seen = true;
            if (running.current === mine) setWaited(true);
          } else if (!PASSING.has(code) || (!seen && tries >= TRIES)) throw error;
        }
      const gone = Date.now() - since;
      if (gone >= FOLLOW_MS) throw new ApiError(STOPPED);
      await wait(gone < OFTEN_FOR_MS ? REPORT_MS : SELDOM_MS);
      if (running.current !== mine) throw new ApiError(STOPPED); // nobody reads it
    }
  };
  const load = (cursor?: string) => {
    if (!isCopy) return Promise.resolve({ items: [], next_cursor: null });
    return cursor === undefined ? firstPage() : listCarried(planId, cursor);
  };
  const pages = usePages(load, JSON.stringify([planId, isCopy, asks]));

  const stopped = pages.state === "failed" && pages.code === STOPPED;
  // Until the report has answered, the numbers can be of before some of these edits.
  const carrying = isCopy && pages.state !== "ready" && (waited || pending);
  if (carrying && !waited) setWaited(true);
  return {
    pages,
    carrying,
    waited: waited || asks > 0,
    stopped,
    look: () => {
      setAsks((before) => before + 1);
    },
  };
}
