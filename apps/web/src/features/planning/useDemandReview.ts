import { useCallback, useEffect, useRef, useState } from "react";

import { readReview, type Reviewed } from "./reviews";
import { codeOf } from "./patience";

export interface DemandReviewRead {
  /** What was read last; null for a plan without a demand review, undefined until it is known. */
  found: Reviewed | null | undefined;
  /** Why it could not be read the last time. */
  code?: string;
  /** Reads it again; what is on screen stays meanwhile. Rejects as the API does. */
  read: () => Promise<Reviewed | null>;
  /** The answer to a change. */
  keep: (found: Reviewed) => void;
}

/** A plan's demand review, read again when the plan moved or has an edit that the review does not know: sign-offs of
 * before it count no more. `onMoved`: the review says that the plan is in another state than `status`. */
export function useDemandReview(
  planId: string,
  status: string,
  newest: number,
  onMoved: () => void,
): DemandReviewRead {
  const [state, setState] = useState<Pick<DemandReviewRead, "found" | "code">>({
    found: undefined,
  });
  /** Answers come in the order they were asked for, or are dropped. */
  const asked = useRef({ last: 0, shown: 0 });
  const plan = useRef({ status, onMoved });
  useEffect(() => {
    plan.current = { status, onMoved };
  });

  const show = useCallback((mine: number, found: Reviewed | null) => {
    if (mine < asked.current.shown) return;
    asked.current.shown = mine;
    setState({ found });
    if (found !== null && found.review.plan_status !== plan.current.status) plan.current.onMoved();
  }, []);
  const read = useCallback(async () => {
    const mine = (asked.current.last += 1);
    try {
      const found = await readReview(planId);
      show(mine, found);
      return found;
    } catch (error) {
      if (mine >= asked.current.shown)
        setState((before) => ({ found: before.found, code: codeOf(error) }));
      throw error;
    }
  }, [planId, show]);
  const keep = useCallback(
    (found: Reviewed) => {
      show((asked.current.last += 1), found);
    },
    [show],
  );

  useEffect(() => {
    read().catch(() => {}); // `code` says why
  }, [read]);
  const review = state.found?.review;
  const isBehind = review !== undefined && (newest > review.seq || status !== review.plan_status);
  const behind = isBehind ? `${status} ${String(newest)}` : undefined;
  useEffect(() => {
    if (behind !== undefined) read().catch(() => {});
  }, [behind, read]);

  return { ...state, read, keep };
}
