import { useEffect, useState } from "react";

import type { Cell, Edit } from "./edits";
import { queryLocks } from "./locks";
import { codeOf, patiently } from "./patience";

/** Cells of the grid whose locks were asked for: a new object each time, which asks again. */
export interface CellAsked {
  cell: Cell;
  row: string;
  period: string;
}

export interface CellLocks {
  /** `reading`: what is in `items` may not be all of them. */
  state: "reading" | "known" | "failed";
  /** The locks that hold any of the cells, the newest first. */
  items: Edit[];
  /** They could not be read, and have not been since: the plan's locks stand in for them. */
  isUnread: boolean;
  code: string | undefined;
  retry: () => void;
}

interface Answer {
  asked: CellAsked;
  attempt: number;
  /** The plan's locks as they were known then. */
  list: Edit[];
  items: Edit[];
  code?: string;
}

const keyOf = ({ cell }: CellAsked) => JSON.stringify(cell);

/** The locks that hold the cells `asked`; undefined when none were. They are asked for again when the plan's locks
 * (`list`) change, and one that left those is gone at once. */
export function useCellLocks(
  planId: string,
  asked: CellAsked | undefined,
  list: Edit[],
): CellLocks | undefined {
  const [answer, setAnswer] = useState<Answer>();
  const [attempt, setAttempt] = useState(0);
  useEffect(() => {
    if (asked === undefined) return;
    let current = true;
    const settle = (found: Pick<Answer, "items" | "code">) => {
      if (current) setAnswer({ asked, attempt, list, ...found });
    };
    patiently(
      () => queryLocks(planId, asked.cell),
      () => current,
    ).then(
      (items) => {
        settle({ items });
      },
      (error: unknown) => {
        settle({ items: [], code: codeOf(error) });
      },
    );
    return () => {
      current = false;
    };
  }, [planId, asked, list, attempt]);

  if (asked === undefined) return undefined;
  const retry = () => {
    setAttempt((before) => before + 1);
  };
  // What is known of other cells says nothing of these.
  const known = answer !== undefined && keyOf(answer.asked) === keyOf(asked) ? answer : undefined;
  if (known === undefined)
    return { state: "reading", items: [], isUnread: false, code: undefined, retry };
  const isNewest = known.asked === asked && known.list === list && known.attempt === attempt;
  const had = new Set(known.list.map(({ id }) => id));
  const has = new Set(list.map(({ id }) => id));
  return {
    state: !isNewest ? "reading" : known.code === undefined ? "known" : "failed",
    items: known.items.filter(({ id }) => has.has(id) || !had.has(id)),
    isUnread: known.code !== undefined,
    code: isNewest ? known.code : undefined,
    retry,
  };
}
