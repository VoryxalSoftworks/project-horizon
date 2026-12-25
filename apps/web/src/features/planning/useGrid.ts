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
  /** The edits that all of its numbers include, and those that some do: pages can come before and after an edit. */
  seq: number;
  newest: number;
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
  /** The edits that every number here includes, and the newest that one of them does. */
  seq: number;
  newest: number;
  /** An edit was still being applied when the numbers were read. */
  pending: boolean;
  /** Rows are on their way. */
  busy: boolean;
  /** Reads the next page inside a row, or again what failed. */
  read: (path: Path) => void;
  /** Reads again all the rows that are here, and then changes them at once. Until then they stay. */
  refresh: () => void;
  /** Why the numbers could not be read again. */
  refreshCode?: string;
}

interface Read {
  key: string;
  periods: string[];
  demand: Grid["demand_type"];
  preparing: boolean;
  pending: boolean;
  refreshing: boolean;
  refreshCode?: string;
  inside: ReadonlyMap<string, Inside>;
}

const nothing = (key: string): Read => ({
  key,
  periods: [],
  demand: null,
  preparing: false,
  pending: false,
  refreshing: false,
  inside: new Map(),
});

const codeOf = (error: unknown) => (error instanceof ApiError ? error.code : "unexpected");

/** The first page failed: there is nothing to read again, but to try. */
const isMissing = ({ rows, code }: Inside) => rows.length === 0 && code !== undefined;

/** The rows inside a row with one more page of them. */
function withPage(before: Inside | undefined, answer: Grid): Inside {
  return {
    rows: [...(before?.rows ?? []), ...answer.rows],
    seq: Math.min(before?.seq ?? Infinity, answer.seq),
    newest: Math.max(before?.newest ?? 0, answer.seq),
    next: answer.next_cursor,
    loading: false,
  };
}

const wait = (ms: number) => new Promise((resolve) => setTimeout(resolve, ms));

interface Running {
  key: string;
  inside: Set<string>;
  refreshing: boolean;
}

/** The rows of a view: the first level's, and those inside each open row. An answer for an earlier view is dropped. */
export function useGrid(planId: string, view: View): GridState {
  const { open, ...asked } = view;
  const key = JSON.stringify([planId, asked]);
  const [stored, setRead] = useState(() => nothing(key));
  const read = stored.key === key ? stored : nothing(key);
  /** The requests of the view on screen, by the row they are inside of. */
  const running = useRef<Running>({ key: "", inside: new Set(), refreshing: false });

  const change = (update: (before: Read) => Read) => {
    setRead((before) => update(before.key === key ? before : nothing(key)));
  };

  const attempt = async (mine: Running, path: Path, cursor?: string): Promise<Grid> => {
    let preparing = false;
    for (let tries = 1; ; tries += 1) {
      try {
        return await readRows(planId, view, path, cursor);
      } catch (error) {
        const code = codeOf(error);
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

  /** What is inside a row, as far down as it was read before. */
  const again = async (mine: Running, path: Path, count: number) => {
    let inside: Inside | undefined;
    let pending: boolean;
    do {
      const answer = await attempt(mine, path, inside?.next ?? undefined);
      inside = withPage(inside, answer);
      ({ pending } = answer);
    } while (inside.next !== null && inside.rows.length < count);
    return { inside, pending };
  };

  const refresh = async () => {
    const mine = running.current;
    if (mine.refreshing) return;
    mine.refreshing = true;
    change((before) => ({ ...before, refreshing: true, refreshCode: undefined }));
    // The rows inside a closed one are read when it opens again.
    const shown = [[], ...open]
      .map((path) => [pathKey(path), path] as const)
      .flatMap(([name, path]) => {
        const inside = read.inside.get(name);
        return inside === undefined || inside.loading || isMissing(inside)
          ? []
          : [{ name, path, inside }];
      });
    const found = new Map<string, Inside>();
    let pending = false;
    const left = [...shown];
    const work = async () => {
      for (let one = left.shift(); one !== undefined; one = left.shift()) {
        const answer = await again(mine, one.path, one.inside.rows.length);
        found.set(one.name, answer.inside);
        pending ||= answer.pending;
      }
    };
    try {
      await Promise.all(Array.from({ length: AT_ONCE }, work));
      if (running.current !== mine) return;
      change((before) => ({
        ...before,
        preparing: false,
        refreshing: false,
        pending,
        inside: new Map(
          [...before.inside].flatMap(([name, inside]) => {
            // One that changed meanwhile, such as by its next page, stays as it is: its `seq` says that it is behind.
            if (inside.loading || inside !== read.inside.get(name))
              return [[name, inside] as const];
            const now = found.get(name);
            return now === undefined ? [] : [[name, now] as const];
          }),
        ),
      }));
    } catch (error) {
      left.length = 0; // the others stop too
      if (running.current === mine)
        change((before) => ({
          ...before,
          preparing: false,
          refreshing: false,
          refreshCode: codeOf(error),
        }));
    } finally {
      mine.refreshing = false;
    }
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
        pending: answer?.pending ?? before.pending,
        inside: new Map(before.inside).set(name, made(before.inside.get(name))),
      }));
    };
    mine.inside.add(name);
    attempt(mine, path, cursor).then(
      (answer) => {
        settle((before) => withPage(cursor === undefined ? undefined : before, answer), answer);
      },
      (error: unknown) => {
        settle((before) => ({
          ...(before ?? { rows: [], seq: Infinity, newest: 0, next: null }),
          loading: false,
          code: codeOf(error),
        }));
      },
    );
  };

  const { lines, missing } = linesOf(read.inside, new Set(open.map(pathKey)), view.rows.length);

  useEffect(() => {
    running.current = { key, inside: new Set(), refreshing: false };
    return () => {
      // Nothing is kept of a view that is left: a page on its way would never arrive when the view comes back.
      running.current = { key: "", inside: new Set(), refreshing: false };
      setRead(nothing(""));
    };
  }, [key]);
  useEffect(() => {
    const { inside } = running.current;
    for (const path of missing) if (inside.size < AT_ONCE && !inside.has(pathKey(path))) ask(path);
  });

  const first = read.inside.get(pathKey([]));
  // Rows inside a closed one count too: it opens with the numbers it has.
  const here = [...read.inside.values()];
  return {
    state: stateOf(first, read.preparing),
    code: first?.code,
    periods: read.periods,
    demand: read.demand,
    lines,
    seq: Math.min(...here.map(({ seq }) => seq)), // Infinity without any: nothing to read again
    newest: Math.max(0, ...here.map(({ newest }) => newest)),
    pending: read.pending,
    busy: read.refreshing || missing.length > 0 || here.some(({ loading }) => loading),
    refresh: () => void refresh(),
    refreshCode: read.refreshCode,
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
