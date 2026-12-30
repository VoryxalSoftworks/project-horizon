/** The rows of a plan for a sheet: all of them, where the grid of the web app reads the ones on screen. */
import { readRows, type Grid } from "../features/planning/api";
import { patiently } from "../features/planning/patience";
import type { Path, View } from "../features/planning/view";
import { MAX_NUMBERS, MAX_ROWS } from "./snapshot";

export interface Rows {
  periods: string[];
  paths: Path[];
  /** The names of each row's levels; null where master data has none. */
  names: (string | null)[][];
  numbers: number[][];
  /** The edits that every number has. */
  seq: number;
  /** Edits are still being applied: the numbers are of before them. */
  pending: boolean;
}

/** 200 of the 600 tokens that a person has in a minute. */
const MAX_REQUESTS = 40;
const AT_ONCE = 2;

/** More than a sheet takes: the person has to filter. */
export class TooMuch extends Error {}

/** Every row of the view's last level, under those of the level before it. */
export async function readAll(planId: string, view: View, onPreparing: () => void): Promise<Rows> {
  let requests = 0;
  let stopped = false;
  let count = 0;
  let periods: string[] = [];
  let seq = Infinity;
  let pending = false;

  const pages = async (path: Path): Promise<Grid["rows"]> => {
    const rows: Grid["rows"] = [];
    let cursor: string | undefined;
    do {
      requests += 1;
      if (requests > MAX_REQUESTS) throw new TooMuch();
      const page = await patiently(
        () => readRows(planId, view, path, cursor),
        () => !stopped,
        onPreparing,
      );
      rows.push(...page.rows);
      cursor = page.next_cursor ?? undefined;
      periods = page.periods;
      seq = Math.min(seq, page.seq);
      pending ||= page.pending;
      if (path.length === view.rows.length - 1) count += page.rows.length;
      if (count > MAX_ROWS || count * periods.length > MAX_NUMBERS) throw new TooMuch();
    } while (cursor !== undefined);
    return rows;
  };

  const lineOf = (outer: Grid["rows"], row: Grid["rows"][number]) => {
    const line = [...outer, row];
    return {
      path: line.map(({ code }) => code),
      names: line.map(({ name }) => name),
      numbers: row.consensus,
    };
  };
  const first = await pages([]);
  let lines: ReturnType<typeof lineOf>[];
  if (view.rows.length === 1) lines = first.map((row) => lineOf([], row));
  else {
    if (requests + first.length > MAX_REQUESTS) throw new TooMuch();
    const inside = new Map<number, Grid["rows"]>();
    const left = [...first.entries()];
    const work = async () => {
      for (let one = left.shift(); one !== undefined && !stopped; one = left.shift())
        inside.set(one[0], await pages([one[1].code]));
    };
    try {
      await Promise.all(Array.from({ length: AT_ONCE }, work));
    } finally {
      stopped = true;
    }
    lines = first.flatMap((outer, place) =>
      (inside.get(place) ?? []).map((row) => lineOf([outer], row)),
    );
  }
  return {
    periods,
    paths: lines.map(({ path }) => path),
    names: lines.map(({ names }) => names),
    numbers: lines.map(({ numbers }) => numbers),
    seq: Number.isFinite(seq) ? seq : 0,
    pending,
  };
}
