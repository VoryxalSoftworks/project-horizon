import { useEffect, useRef, useState } from "react";

import { countComments } from "./comments";
import type { Known } from "./locks";
import { codeOf, patiently } from "./patience";
import type { Line, RowsPage } from "./useGrid";
import { gridKey, pageKey, pathKey, type View } from "./view";

/** Pages asked for at once: fewer than of the numbers, which go first. */
const AT_ONCE = 2;

export interface CommentCounts {
  /** How many comments are on the cells of a row, by period, and whether that was read. */
  of: (page: RowsPage, key: string) => { counts: readonly number[]; known: Known };
  /** Why some could not be read. */
  code: string | undefined;
  retry: () => void;
  /** A comment was written here: the pages in sight are asked for again, and until then keep their marks. */
  again: () => void;
}

interface Read {
  key: string;
  /** By page: what it was asked at, and its rows with a comment. */
  pages: ReadonlyMap<string, { at: number; rows: ReadonlyMap<string, number[]> }>;
  code?: string;
}

const nothing = (key: string): Read => ({ key, pages: new Map() });

/** How many comments are on the cells of the rows in sight (`shown`), asked for after the numbers. Those that others
 * write meanwhile come with another view, or when the page is loaded again. */
export function useCommentCounts(
  planId: string,
  view: View,
  shown: RowsPage[],
  lines: Line[],
  busy: boolean,
): CommentCounts {
  const key = gridKey(planId, view);
  const [stored, setRead] = useState(() => nothing(key));
  const read = stored.key === key ? stored : nothing(key);
  /** Goes up with each comment that is written here. */
  const [at, setAt] = useState(0);
  /** The pages on their way, with the `at` that each was asked at. */
  const running = useRef(new Map<string, number>());

  const change = (update: (before: Read) => Read) => {
    setRead((before) => update(before.key === key ? before : nothing(key)));
  };
  const ask = (page: RowsPage, codes: (string | null)[]) => {
    const mine = running.current;
    const name = pageKey(page);
    // A page that came stays in `running` until the state has it, or a render between the two would ask for it again.
    const settle = (update: (before: Read) => Read) => {
      if (running.current === mine) change(update);
    };
    mine.set(name, at);
    patiently(
      () => countComments(planId, view, page.path, codes),
      () => running.current === mine,
    ).then(
      (answer) => {
        const rows = new Map(
          answer.rows.map((row) => [pathKey([...page.path, row.code]), row.comments]),
        );
        settle((before) => ({ ...before, pages: new Map(before.pages).set(name, { at, rows }) }));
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
  useEffect(() => {
    for (const [name, asked] of running.current)
      if (read.pages.get(name)?.at === asked) running.current.delete(name);
    if (busy || read.code !== undefined) return;
    for (const page of shown) {
      if (running.current.size >= AT_ONCE) return;
      const name = pageKey(page);
      if (read.pages.get(name)?.at === at || running.current.has(name)) continue;
      const codes = lines.flatMap((line) =>
        line.kind === "row" && pageKey(line.page) === name ? [line.row.code] : [],
      );
      if (codes.length > 0) ask(page, codes); // none: the rows in sight are of the view before
    }
  });

  return {
    of: (page, row) => {
      const found = read.pages.get(pageKey(page));
      const known = found?.at === at ? "known" : read.code === undefined ? "reading" : "failed";
      return { counts: found?.rows.get(row) ?? [], known };
    },
    code: read.code,
    retry: () => {
      change((before) => ({ ...before, code: undefined }));
    },
    again: () => {
      setAt((before) => before + 1);
    },
  };
}
