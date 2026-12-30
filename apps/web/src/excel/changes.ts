/** What a person changed in a sheet: its table as it is now, against what was read. */
import { cellOf, type Cell } from "../features/planning/edits";
import type { Path } from "../features/planning/view";
import { cellKey, codesOf, rowKey, seenAt, type Seen, type Snapshot } from "./snapshot";

/** The table of a sheet: its titles, and its cells' values by row. */
export interface Table {
  titles: readonly string[];
  values: readonly (readonly unknown[])[];
}

export type Refusal =
  | "empty"
  | "text"
  | "negative"
  | "too_large"
  /** A row that the plan's sheet did not have. */
  | "unknown_row"
  | "same_row"
  /** A column of periods, or of codes, that is not there any more. */
  | "no_column";

export interface Change {
  key: string;
  path: Path;
  /** The first day of its period. */
  period: string;
  cell: Cell;
  seen: Seen;
  value: number;
}

export interface Problem {
  key: string;
  why: Refusal;
  /** What the sheet says of the row, or the title of the column. */
  row?: string;
  period?: string;
}

export interface Changes {
  changes: Change[];
  problems: Problem[];
  /** The place in the table of each row and period that was read, for those that are there once. */
  rows: ReadonlyMap<number, number>;
  columns: ReadonlyMap<number, number>;
}

/** The most that the API takes. */
const LARGEST = 1e15;
/** Of a number: Excel keeps 15 digits, the API 17. */
const ROUNDING = 1e-13;

/** Whether two numbers differ by no more than what Excel rounds away. */
export const isSame = (one: number, other: number): boolean =>
  Math.abs(one - other) <= ROUNDING * Math.max(Math.abs(one), Math.abs(other));

const isBlank = (value: unknown): boolean => value === "" || value === null || value === undefined;

const textOf = (value: unknown): string =>
  typeof value === "string" || typeof value === "number" ? String(value) : "";

/** What is wrong with a cell as a new total; undefined for a number that can be one. */
function refusalOf(value: unknown): Refusal | undefined {
  if (isBlank(value)) return "empty";
  if (typeof value !== "number" || !Number.isFinite(value)) return "text";
  if (value < 0) return "negative";
  return value > LARGEST ? "too_large" : undefined;
}

/** The table's rows are found by their codes and its columns by their titles, so it can be sorted, filtered and moved,
 * and have columns of the person's own. */
export function changesOf(snapshot: Snapshot, table: Table): Changes {
  const problems: Problem[] = [];
  const found = (title: string) => {
    const place = table.titles.indexOf(title);
    if (place < 0) problems.push({ key: `column ${title}`, why: "no_column", row: title });
    return place;
  };
  const codes = snapshot.codes.map(found);
  const columns = new Map(
    snapshot.titles
      .map((title, period) => [period, found(title)] as const)
      .filter(([, at]) => at >= 0),
  );
  const rows = new Map<number, number>();
  if (codes.some((at) => at < 0)) return { changes: [], problems, rows, columns };

  const known = new Map(
    snapshot.paths.map((path, row) => [rowKey(codesOf(path, snapshot.outside)), row]),
  );
  const twice = new Set<number>();
  for (const [place, values] of table.values.entries()) {
    if (values.every(isBlank)) continue;
    const names = codes.map((at) => textOf(values[at]));
    const row = known.get(rowKey(names));
    if (row === undefined)
      problems.push({ key: `row ${String(place)}`, why: "unknown_row", row: names.join(" · ") });
    else if (rows.has(row)) twice.add(row);
    else rows.set(row, place);
  }
  for (const row of twice) {
    rows.delete(row);
    const names = codesOf(snapshot.paths[row] ?? [], snapshot.outside);
    problems.push({ key: `twice ${String(row)}`, why: "same_row", row: names.join(" · ") });
  }

  const changes: Change[] = [];
  for (const [row, place] of [...rows].sort(([one], [other]) => one - other))
    for (const [column, at] of columns) {
      const [path, period] = [snapshot.paths[row], snapshot.periods[column]];
      if (path === undefined || period === undefined) continue;
      const key = cellKey(row, column);
      const seen = seenAt(snapshot, row, column);
      const value = table.values[place]?.[at];
      const why = refusalOf(value);
      if (why !== undefined)
        problems.push({
          key,
          why,
          row: codesOf(path, snapshot.outside).join(" · "),
          period,
        });
      else if (!isSame(Number(value), seen.number))
        changes.push({
          key,
          path,
          period,
          cell: cellOf(snapshot.view, path, period),
          seen,
          value: Number(value),
        });
    }
  return { changes, problems, rows, columns };
}
