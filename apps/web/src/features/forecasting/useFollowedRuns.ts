import { useEffect, useMemo, useState } from "react";

import { getRun, type Run, type RunReview } from "./api";
import { isUnsettled, stateOf } from "./state";

/** How often a run that changes by itself is read: often at first, then less, since one may take hours. */
export const OFTEN_MS = 5_000;
export const SELDOM_MS = 30_000;
export const OFTEN_FOR_MS = 5 * 60_000;
/** The most runs read at a time. */
const MOST = 20;

export interface Followed<T extends Run> {
  /** The runs given, each as it was last read. */
  runs: (T | RunReview)[];
  /** The run asked for, once the API has it. */
  asked?: T | RunReview;
  /** The time of the last reads: states depend on it. */
  now: number;
  /** For how long the page has waited for the run asked for. */
  waited: number;
}

interface Options {
  /** A run that was asked for, and when: without the time, since the page opened. */
  askedId?: string;
  askedAt?: number;
  /** More runs that say where one is, such as the published one; they are not read again. */
  others?: readonly Run[];
  /** The run was just asked to stop: it is read often again. */
  isCancelling?: boolean;
}

/**
 * Keeps the runs that change by themselves up to date, and waits for one that was asked for: the API has none until a
 * worker takes the request. Each is read by its id, so a list keeps its place. Nothing is read with the page hidden.
 */
export function useFollowedRuns<T extends Run>(
  given: readonly T[],
  { askedId, askedAt, others = [], isCancelling = false }: Options = {},
): Followed<T> {
  const [read, setRead] = useState<ReadonlyMap<string, RunReview>>(new Map());
  const [opened] = useState(() => Date.now());
  const [now, setNow] = useState(opened);

  const runs = useMemo(() => {
    const known: (T | RunReview)[] = given.map((run) => read.get(run.id) ?? run);
    const asked = askedId === undefined ? undefined : read.get(askedId);
    return asked === undefined || known.some(({ id }) => id === askedId)
      ? known
      : [asked, ...known];
  }, [given, read, askedId]);
  const asked = runs.find(({ id }) => id === askedId);

  const wanted = runs
    .filter((run) => isUnsettled(stateOf(run, [...runs, ...others], now)))
    .map(({ id }) => id);
  const waiting = askedId !== undefined && asked === undefined;
  if (waiting) wanted.unshift(askedId);
  const ids = wanted.slice(0, MOST).join(" ");

  useEffect(() => {
    if (ids === "") return;
    const since = Date.now();
    let current = true;
    let timer: ReturnType<typeof setTimeout> | undefined;
    const next = () => {
      const pause = Date.now() - since < OFTEN_FOR_MS ? OFTEN_MS : SELDOM_MS;
      timer = setTimeout(() => void look(), pause);
    };
    const look = async () => {
      if (!document.hidden) {
        // One that cannot be read now, or is not there yet, is read again.
        const answers = await Promise.allSettled(ids.split(" ").map((id) => getRun(id)));
        if (!current) return;
        const found = answers.flatMap((one) => (one.status === "fulfilled" ? [one.value] : []));
        setRead((before) => new Map([...before, ...found.map((run) => [run.id, run] as const)]));
        setNow(Date.now());
      }
      next();
    };
    if (waiting)
      void look(); // it may be there already
    else next();
    return () => {
      current = false;
      clearTimeout(timer);
    };
  }, [ids, waiting, isCancelling]);

  return { runs, asked, now, waited: now - (askedAt ?? opened) };
}
