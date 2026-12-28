import { useCallback, useEffect, useRef, useState } from "react";

import { ApiError } from "../../lib/apiError";
import type { Pages } from "../../lib/usePages";
import { listEdits, type Edit } from "./edits";
import type { LivePlan } from "./useLivePlan";

/** While an edit is being applied: how often the list is read again, at first and later. */
export const OFTEN_MS = 1000;
const OFTEN_FOR_MS = 30_000;
const SELDOM_MS = 5000;
/** After this, the screen says that an edit can take minutes. */
export const LONG_MS = 30_000;
/** After this it is read only when asked: a page that reads on its own keeps an idle session from ending. */
export const FOLLOW_MS = 300_000;

interface Read {
  edits: Edit[]; // the newest first
  next: string | null;
  loading: boolean;
  code?: string;
  /** How often there were edits between two readings that neither has. */
  missed?: number;
}

export interface Edits {
  pages: Pages<Edit>;
  /** Every edit up to this one has ended: numbers that include them are the newest. */
  settled: number;
  /** An edit is still being applied. */
  pending: boolean;
  /** The edit that is next has been applied for a while: a large one takes minutes. */
  long: boolean;
  /** An edit has waited so long that the list is not read on its own any more. */
  stopped: boolean;
  /** Goes up when the list started again without some edits that were made meanwhile. */
  missed: number;
  /** Reads the newest edits again, and goes on while one of them is being applied. */
  look: () => void;
  /** An edit that was just made. */
  add: (edit: Edit) => void;
}

/** A list that is still behind after it was read, live: how long until it is read again. */
export const AGAIN_MS = 5000;

/** The newest page over what is here. An edit never leaves the list, and one that ended never changes, so older pages
 * stay; but not when edits between them were missed, or when one of them still waits. */
export function merged(before: Read | undefined, edits: Edit[], next: string | null): Read {
  const fresh: Read = { edits, next, loading: false };
  const oldest = edits.at(-1)?.seq ?? 0;
  const older = (before?.edits ?? []).filter((edit) => edit.seq < oldest);
  if (before === undefined || older[0]?.seq !== oldest - 1) return fresh;
  if (older.some((edit) => edit.status === "pending")) return fresh;
  return { ...before, edits: [...edits, ...older] };
}

const codeOf = (error: unknown) => (error instanceof ApiError ? error.code : "unexpected");

/** The edits of a plan, read again while one of them is being applied. `seen`: the newest edit that the grid knows of,
 * which can be one that the list does not have yet. `carrying`: the edits of an earlier version are being applied, which
 * `useCarried` follows; the list is then read when they are done. `live`: how the plan is now, as long as that is told.
 * The list is then read when it is behind and not each second, at a moment of its own: everybody who has the plan open is
 * told at once, and each reads the numbers after the list. An edit made here is read at once. */
export function useEdits(
  planId: string,
  seen: { seq: number; pending: boolean },
  carrying = false,
  live?: LivePlan["now"],
): Edits {
  const [read, setRead] = useState<Read>();
  /** Answers of the first page come in the order they were asked for, or are dropped. */
  const asked = useRef({ last: 0, shown: 0 });

  /** How often a person asked, and the time of asking that was given up. */
  const [asks, setAsks] = useState(0);
  const [stoppedAt, setStoppedAt] = useState<number>();

  const readNewest = useCallback(async () => {
    const mine = (asked.current.last += 1);
    try {
      const page = await listEdits(planId);
      if (mine < asked.current.shown) return;
      asked.current.shown = mine;
      setRead((before) => {
        // An edit that was just made can be newer than an answer that was on its way.
        const newest = page.items[0]?.seq ?? 0;
        const made = (before?.edits ?? []).filter((edit) => edit.seq > newest);
        const found = merged(before, page.items, page.next_cursor);
        const skipped =
          before !== undefined &&
          before.code === undefined &&
          (page.items.at(-1)?.seq ?? 0) > (before.edits[0]?.seq ?? 0) + 1;
        const missed = (before?.missed ?? 0) + (skipped ? 1 : 0);
        return { ...found, missed, edits: [...made, ...found.edits] };
      });
    } catch (error) {
      setRead((before) =>
        before === undefined || before.code !== undefined
          ? { edits: [], next: null, loading: false, code: codeOf(error) }
          : before,
      );
    }
  }, [planId]);

  useEffect(() => {
    void readNewest();
  }, [readNewest, carrying]);

  const edits = read?.edits ?? [];
  const newest = edits[0]?.seq ?? 0;
  const waiting = edits.findLast((edit) => edit.status === "pending");
  const known = read !== undefined && read.code === undefined;
  const ended = waiting === undefined ? newest : waiting.seq - 1;
  const isLive = live !== undefined;
  const following =
    known && !carrying && !isLive && (waiting !== undefined || seen.pending || seen.seq > newest);
  const [mine, setMine] = useState<number[]>([]);
  const readAt = useRef(0);
  const pace = (live?.pace ?? 0) * 1000;
  const told = live?.settled ?? 0;
  const isBehind =
    known &&
    !carrying &&
    isLive &&
    (Math.max(live.seq, seen.seq) > newest || (waiting !== undefined && waiting.seq <= told));
  const minePending = edits.filter((edit) => edit.status === "pending" && mine.includes(edit.seq));
  /** An edit made here has ended, whoever made those before it. */
  const mineEnded = minePending.some((edit) => edit.seq <= told);
  useEffect(() => {
    if (!isBehind) return;
    let current = true;
    let timer: ReturnType<typeof setTimeout> | undefined;
    const readIn = (wait: number) => {
      timer = setTimeout(() => {
        if (document.hidden) return; // until somebody looks
        readAt.current = Date.now();
        void readNewest().then(() => {
          if (current) readIn(Math.max(AGAIN_MS, pace));
        });
      }, wait);
    };
    const spread = () =>
      mineEnded ? 0 : Math.max(Math.random() * pace, readAt.current + pace - Date.now());
    const seenAgain = () => {
      if (document.hidden) return;
      clearTimeout(timer);
      readIn(spread());
    };
    readIn(spread());
    document.addEventListener("visibilitychange", seenAgain);
    return () => {
      current = false;
      clearTimeout(timer);
      document.removeEventListener("visibilitychange", seenAgain);
    };
  }, [isBehind, mineEnded, pace, readNewest]);

  /** An edit made here is looked at now and then all the same: a connection can be lost without a word. */
  const mineWaits = known && !carrying && isLive && minePending.length > 0 && !mineEnded;
  useEffect(() => {
    if (!mineWaits) return;
    const since = Date.now();
    const timer = setInterval(() => {
      if (!document.hidden && Date.now() - since < FOLLOW_MS) void readNewest();
    }, SELDOM_MS);
    return () => {
      clearInterval(timer);
    };
  }, [mineWaits, readNewest]);
  useEffect(() => {
    if (!following) return;
    const since = Date.now();
    let current = true;
    let timer: ReturnType<typeof setTimeout> | undefined;
    const next = () => {
      const waited = Date.now() - since;
      if (waited >= FOLLOW_MS) {
        setStoppedAt(asks);
        return;
      }
      const pause = waited < OFTEN_FOR_MS ? OFTEN_MS : SELDOM_MS;
      timer = setTimeout(() => {
        void (document.hidden ? Promise.resolve() : readNewest()).then(() => {
          if (current) next();
        });
      }, pause);
    };
    next();
    return () => {
      current = false;
      clearTimeout(timer);
    };
  }, [following, readNewest, asks]);

  const next = following || isLive ? waiting?.seq : undefined;
  const [longFor, setLongFor] = useState<number>();
  useEffect(() => {
    if (next === undefined) return;
    const timer = setTimeout(() => {
      setLongFor(next);
    }, LONG_MS);
    return () => {
      clearTimeout(timer);
    };
  }, [next]);

  const more = () => {
    const cursor = read?.next;
    if (cursor === null || cursor === undefined) return;
    setRead((before) => before && { ...before, loading: true, code: undefined });
    listEdits(planId, cursor).then(
      (page) => {
        // Not over a list that started again meanwhile.
        setRead((before) =>
          before?.next === cursor
            ? {
                missed: before.missed,
                edits: [...before.edits, ...page.items],
                next: page.next_cursor,
                loading: false,
              }
            : before,
        );
      },
      (error: unknown) => {
        setRead((before) =>
          before?.next === cursor ? { ...before, loading: false, code: codeOf(error) } : before,
        );
      },
    );
  };

  const failed = read?.code !== undefined && edits.length === 0;
  return {
    pages: {
      state: read === undefined ? "loading" : failed ? "failed" : "ready",
      code: read?.code,
      items: edits,
      more: read === undefined || read.next === null || read.loading ? undefined : more,
      loadingMore: read?.loading ?? false,
    },
    settled: carrying ? 0 : ended,
    pending: waiting !== undefined || seen.pending,
    long: next !== undefined && longFor === next,
    stopped: following && stoppedAt === asks,
    missed: read?.missed ?? 0,
    look: () => {
      setAsks((before) => before + 1);
      void readNewest();
    },
    add: (edit) => {
      setMine((before) => [...before, edit.seq]);
      setRead((before) => {
        const others = (before?.edits ?? []).filter((one) => one.seq !== edit.seq);
        // One that came back from a repeated request can be older than the newest.
        const all = [...others, edit].sort((one, other) => other.seq - one.seq);
        return { next: null, loading: false, ...before, code: undefined, edits: all };
      });
      setAsks((before) => before + 1);
      void readNewest();
    },
  };
}
