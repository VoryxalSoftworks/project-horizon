import { useEffect, useRef, useState } from "react";

import type { RowsPage } from "./useGrid";
import type { Edit } from "./edits";
import { listLocks, readLocks, type Known, type LockRow } from "./locks";
import { codeOf, patiently } from "./patience";
import type { Edits } from "./useEdits";
import { gridKey, pageKey, pathKey, type View } from "./view";

/** Pages asked for at once: fewer than of the numbers, which go first. */
const AT_ONCE = 2;

export interface Locks {
  /** Those in force, the newest first, as far as they were read. */
  list: Edit[];
  /** How many pages of rows have theirs. */
  pagesRead: number;
  /** A lock or an unlock is still being applied. */
  pending: boolean;
  /** Why they could not be read. */
  code: string | undefined;
  retry: () => void;
  /** What is locked in a row, and whether that is the newest. */
  of: (page: RowsPage, key: string) => { row: LockRow | undefined; known: Known };
}

interface Page {
  /** The `applied` that it was asked at. */
  at: string;
  rows: ReadonlyMap<string, LockRow>;
}

interface Read {
  key: string;
  pages: ReadonlyMap<string, Page>;
  code?: string;
}

const nothing = (key: string): Read => ({ key, pages: new Map() });

/** What the log has of locks: it changes with each lock and unlock that is made (`made`) and applied (`applied`), and
 * when events were missed, which can be any. */
function eventsOf({ pages, missed }: Edits) {
  const events = pages.items.filter(({ operation }) => ["lock", "unlock"].includes(operation));
  const waiting = events.filter(({ status }) => status === "pending").map(({ seq }) => seq);
  const newest = events.find(({ status }) => status === "applied")?.seq ?? 0;
  const applied = JSON.stringify([missed, newest]);
  return { applied, made: JSON.stringify([applied, waiting]), pending: waiting.length > 0 };
}

/** The locks of a plan, and what they hold of the rows in sight (`shown`), which is asked after the numbers, only when
 * the plan has locks, and again only after a lock or an unlock was applied. Until then the marks of before stay.
 * `carrying`: the edits of an earlier version are being applied, and its locks with them. */
export function useLocks(
  planId: string,
  view: View,
  shown: RowsPage[],
  busy: boolean,
  edits: Edits,
  carrying: boolean,
): Locks {
  const key = gridKey(planId, view);
  const [stored, setRead] = useState(() => nothing(key));
  const read = stored.key === key ? stored : nothing(key);
  const [list, setList] = useState<{ at?: string; items: Edit[]; code?: string }>({ items: [] });
  const [attempt, setAttempt] = useState(0);
  /** The pages on their way, with the `applied` that each was asked at. */
  const running = useRef(new Map<string, string>());

  const { applied, made, pending } = eventsOf(edits);
  const ready = !carrying && edits.pages.state !== "loading";
  useEffect(() => {
    if (!ready) return;
    let current = true;
    patiently(
      () => listLocks(planId),
      () => current,
    ).then(
      (items) => {
        if (current) setList({ at: made, items });
      },
      (error: unknown) => {
        if (current) setList((before) => ({ ...before, code: codeOf(error) }));
      },
    );
    return () => {
      current = false;
    };
  }, [planId, ready, made, attempt]);

  const listed = ready && list.at === made && list.code === undefined;
  const none = listed && list.items.length === 0 && !pending;

  const change = (update: (before: Read) => Read) => {
    setRead((before) => update(before.key === key ? before : nothing(key)));
  };
  const ask = (page: RowsPage) => {
    const mine = running.current;
    const name = pageKey(page);
    // A page that came stays in `running` until the state has it, or a render between the two would ask for it again.
    const settle = (update: (before: Read) => Read) => {
      if (running.current === mine) change(update);
    };
    mine.set(name, applied);
    patiently(
      () => readLocks(planId, view, page.path, page.cursor),
      () => running.current === mine,
    ).then(
      (answer) => {
        const rows = new Map(answer.rows.map((row) => [pathKey([...page.path, row.code]), row]));
        settle((before) => ({
          ...before,
          pages: new Map(before.pages).set(name, { at: applied, rows }),
        }));
      },
      (error: unknown) => {
        mine.delete(name);
        settle((before) => ({ ...before, code: codeOf(error) }));
      },
    );
  };

  useEffect(() => {
    running.current = new Map();
    return () => {
      running.current = new Map(); // what is on its way is not wanted any more
    };
  }, [key]);
  const asks = listed && list.items.length > 0 && !busy && read.code === undefined;
  useEffect(() => {
    for (const [name, at] of running.current)
      if (read.pages.get(name)?.at === at) running.current.delete(name);
    if (!asks) return;
    for (const page of shown) {
      if (running.current.size >= AT_ONCE) return;
      const name = pageKey(page);
      if (read.pages.get(name)?.at !== applied && !running.current.has(name)) ask(page);
    }
  });

  const code = list.code ?? (none ? undefined : read.code);
  return {
    list: list.items,
    pagesRead: read.pages.size,
    pending,
    code,
    retry: () => {
      setList((before) => ({ ...before, code: undefined }));
      change((before) => ({ ...before, code: undefined }));
      if (list.code !== undefined) setAttempt((before) => before + 1);
    },
    of: (page, row) => {
      if (none) return { row: undefined, known: "known" };
      const found = read.pages.get(pageKey(page));
      const isNewest = listed && found?.at === applied;
      return {
        row: found?.rows.get(row),
        known: isNewest ? "known" : code === undefined ? "reading" : "failed",
      };
    },
  };
}
