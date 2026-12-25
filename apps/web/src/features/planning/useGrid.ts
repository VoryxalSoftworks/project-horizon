import { useEffect, useRef, useState } from "react";

import { ApiError } from "../../lib/apiError";
import { readRows, type Grid, type GridRow } from "./api";
import { pathKey, type Path, type View } from "./view";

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

/** Rows read at once: a view opened from its address can have many open rows, and the tenant's readers share a limit. */
const AT_ONCE = 4;

/** The rows inside one row, a page at a time. */
interface Inside {
  rows: GridRow[];
  next: string | null;
  loading: boolean;
  code?: string;
}

/** One line of the table, from top to bottom. */
export type Line =
  | { kind: "row"; key: string; path: Path; row: GridRow; canOpen: boolean; isOpen: boolean }
  /** Rows inside `path` that are not here: on their way, failed, or the next page. */
  | { kind: "loading" | "failed" | "more"; key: string; path: Path; code?: string };

export interface GridState {
  state: "loading" | "preparing" | "failed" | "ready";
  /** Why the first rows did not come. */
  code?: string;
  periods: string[];
  /** The demand of every number here, as the API says it; null for a plan without types. */
  demand: Grid["demand_type"];
  lines: Line[];
  /** Reads the next page inside a row, or again what failed. */
  read: (path: Path) => void;
}

interface Read {
  key: string;
  periods: string[];
  demand: Grid["demand_type"];
  preparing: boolean;
  inside: ReadonlyMap<string, Inside>;
}

const nothing = (key: string): Read => ({
  key,
  periods: [],
  demand: null,
  preparing: false,
  inside: new Map(),
});

const wait = (ms: number) => new Promise((resolve) => setTimeout(resolve, ms));

/** The rows of a view: the first level's, and those inside each open row. An answer for an earlier view is dropped. */
export function useGrid(planId: string, view: View): GridState {
  const { open, ...asked } = view;
  const key = JSON.stringify([planId, asked]);
  const [stored, setRead] = useState(() => nothing(key));
  const read = stored.key === key ? stored : nothing(key);
  /** The requests of the view on screen, by the row they are inside of. */
  const running = useRef({ key: "", inside: new Set<string>() });

  const change = (update: (before: Read) => Read) => {
    setRead((before) => update(before.key === key ? before : nothing(key)));
  };

  const ask = (path: Path, cursor?: string) => {
    const mine = running.current;
    const name = pathKey(path);
    const settle = (made: (before?: Inside) => Inside, answer?: Grid) => {
      mine.inside.delete(name);
      if (running.current !== mine) return;
      change((before) => ({
        ...before,
        preparing: false,
        periods: answer?.periods ?? before.periods,
        demand: answer?.demand_type ?? before.demand,
        inside: new Map(before.inside).set(name, made(before.inside.get(name))),
      }));
    };
    const attempt = async (): Promise<Grid> => {
      let preparing = false;
      for (let tries = 1; ; tries += 1) {
        try {
          return await readRows(planId, view, path, cursor);
        } catch (error) {
          const code = error instanceof ApiError ? error.code : "unexpected";
          preparing ||= code === "grid_not_ready";
          const passing = passingOf(code, preparing);
          if (passing === undefined || tries >= passing.tries || running.current !== mine)
            throw error;
          if (preparing)
            change((before) => (before.preparing ? before : { ...before, preparing: true }));
          await wait(passing.wait);
          if (running.current !== mine) throw error;
        }
      }
    };
    mine.inside.add(name);
    attempt().then(
      (answer) => {
        const { rows, next_cursor } = answer;
        settle(
          (before) => ({
            rows: cursor === undefined ? rows : [...(before?.rows ?? []), ...rows],
            next: next_cursor,
            loading: false,
          }),
          answer,
        );
      },
      (error: unknown) => {
        const code = error instanceof ApiError ? error.code : "unexpected";
        settle((before) => ({
          rows: before?.rows ?? [],
          next: before?.next ?? null,
          loading: false,
          code,
        }));
      },
    );
  };

  const { lines, missing } = linesOf(read.inside, new Set(open.map(pathKey)), view.rows.length);

  useEffect(() => {
    running.current = { key, inside: new Set() };
    return () => {
      // Nothing is kept of a view that is left: a page on its way would never arrive when the view comes back.
      running.current = { key: "", inside: new Set() };
      setRead(nothing(""));
    };
  }, [key]);
  useEffect(() => {
    const { inside } = running.current;
    for (const path of missing) if (inside.size < AT_ONCE && !inside.has(pathKey(path))) ask(path);
  });

  const first = read.inside.get(pathKey([]));
  return {
    state: stateOf(first, read.preparing),
    code: first?.code,
    periods: read.periods,
    demand: read.demand,
    lines,
    read: (path) => {
      const name = pathKey(path);
      const before = read.inside.get(name);
      if (before === undefined || before.loading) return;
      change((now) => {
        const inside = new Map(now.inside);
        if (before.next === null)
          inside.delete(name); // failed at its first page: missing again
        else inside.set(name, { ...before, loading: true, code: undefined });
        return { ...now, inside };
      });
      if (before.next !== null) ask(path, before.next);
    },
  };
}

function stateOf(first: Inside | undefined, preparing: boolean): GridState["state"] {
  if (first === undefined) return preparing ? "preparing" : "loading";
  return first.code !== undefined && first.rows.length === 0 ? "failed" : "ready";
}

/** The table from top to bottom, and the open rows whose inside was never read. */
function linesOf(inside: Read["inside"], open: ReadonlySet<string>, depth: number) {
  const lines: Line[] = [];
  const missing: Path[] = [];
  const add = (path: Path) => {
    const name = pathKey(path);
    const found = inside.get(name);
    if (found === undefined) missing.push(path);
    for (const row of found?.rows ?? []) {
      const at = [...path, row.code];
      const key = pathKey(at);
      const canOpen = at.length < depth;
      const isOpen = canOpen && open.has(key);
      lines.push({ kind: "row", key, path: at, row, canOpen, isOpen });
      if (isOpen) add(at);
    }
    // By how many rows are here: when a page arrives, the place of "load more" is its first row.
    const rest = { key: `${name}…${String(found?.rows.length ?? 0)}`, path, code: found?.code };
    if (found === undefined || found.loading) lines.push({ kind: "loading", ...rest });
    else if (found.code !== undefined) lines.push({ kind: "failed", ...rest });
    else if (found.next !== null) lines.push({ kind: "more", ...rest });
  };
  add([]);
  return { lines, missing };
}
