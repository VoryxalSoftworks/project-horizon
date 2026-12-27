import { useEffect, useRef, useState } from "react";

import { readRanges, type GridRanges, type RangeRow } from "./api";
import { codeOf, patiently } from "./patience";
import type { GridState, RowsPage } from "./useGrid";
import { gridKey, pageKey, pathKey, type View } from "./view";

/** Pages asked for at once: fewer than of the numbers, which go first. */
const AT_ONCE = 2;

/** What the table shows of the ranges. */
export interface Ranges {
  /** By the key of the row. A row without one is on its way, unless there is a `code`. */
  rows: ReadonlyMap<string, RangeRow>;
  /** Why some did not come. */
  code: string | undefined;
  /** How many of the periods, from the first, are as near as those that the forecast was tested on. */
  measured: number;
}

export interface RangesState extends Ranges {
  /** Why there are none at all. */
  unavailable: GridRanges["unavailable"];
  retry: () => void;
}

interface Read extends Ranges {
  key: string;
  unavailable: GridRanges["unavailable"];
  /** The pages that are here. */
  pages: ReadonlySet<string>;
}

const nothing = (key: string): Read => ({
  key,
  rows: new Map(),
  measured: Infinity, // nothing is said to be untested before the API says so
  unavailable: null,
  code: undefined,
  pages: new Set(),
});

/** The ranges of the pages of rows that are on screen, asked for after the numbers and only while `on`. Those read stay
 * while the view does, so turning them on again asks for nothing. */
export function useRanges(planId: string, view: View, on: boolean, grid: GridState): RangesState {
  const key = gridKey(planId, view);
  const [stored, setRead] = useState(() => nothing(key));
  const read = stored.key === key ? stored : nothing(key);
  /** Longer periods have none: the API is not asked. */
  const byWeek = view.bucket === undefined || view.bucket === "week";
  const running = useRef(new Set<string>());
  /** `on`, for a request that waits: turned off, it is not repeated, but an answer on its way is kept. */
  const isOn = useRef(on);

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
    const wanted = () => running.current === mine && isOn.current;
    mine.add(name);
    patiently(() => readRanges(planId, view, page.path, page.cursor), wanted).then(
      (answer) => {
        settle((before) => {
          const rows = new Map(before.rows);
          for (const row of answer.rows) rows.set(pathKey([...page.path, row.code]), row);
          return {
            ...before,
            rows,
            measured: answer.measured_periods,
            unavailable: answer.unavailable,
            pages: new Set(before.pages).add(name),
          };
        });
      },
      (error: unknown) => {
        mine.delete(name);
        // Turned off meanwhile: the page is asked for again when they come back.
        settle((before) => (isOn.current ? { ...before, code: codeOf(error) } : before));
      },
    );
  };

  useEffect(() => {
    running.current = new Set();
    return () => {
      running.current = new Set(); // what is on its way is not wanted any more
    };
  }, [key]);
  useEffect(() => {
    isOn.current = on;
  }, [on]);
  const asks = on && byWeek && !grid.busy && read.unavailable === null && read.code === undefined;
  useEffect(() => {
    for (const name of running.current) if (read.pages.has(name)) running.current.delete(name);
    if (!asks) return;
    // The first one alone: it says whether the plan has any.
    const limit = read.pages.size === 0 ? 1 : AT_ONCE;
    for (const page of grid.pages) {
      if (running.current.size >= limit) return;
      const name = pageKey(page);
      if (!read.pages.has(name) && !running.current.has(name)) ask(page);
    }
  });

  return {
    rows: read.rows,
    measured: read.measured,
    unavailable: byWeek ? read.unavailable : "weeks_only",
    code: read.code,
    retry: () => {
      change((before) => ({ ...before, code: undefined }));
    },
  };
}
