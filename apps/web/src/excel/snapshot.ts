/** What a sheet remembers of the plan it was read from. It is kept in the workbook, so that a change is known after the
 * file was saved and opened again. A workbook can come from anybody: what is in it is checked, and it only says what a
 * person is asked about. The API decides everything else. */
import {
  BUCKETS,
  DEMAND_TYPES,
  HIERARCHIES,
  levelName,
  rowsOf,
  type Bucket,
  type DemandType,
  type Path,
  type View,
} from "../features/planning/view";

/** A number that a planner had before them, and the edits that it had. */
export interface Seen {
  number: number;
  seq: number;
}

export interface Snapshot {
  planId: string;
  /** The view that the rows and numbers are of; nothing in it is open. */
  view: View;
  /** The word for the rows without a code. */
  outside: string;
  /** The titles of the codes' columns, one for each level of the rows. */
  codes: string[];
  /** The titles of the periods' columns, in the order of `periods`. */
  titles: string[];
  periods: string[];
  paths: Path[];
  /** By path, then by period. */
  numbers: number[][];
  /** The edits that all the numbers have. */
  seq: number;
  /** Cells whose number is of another time than the rest, by `cellKey`: those that were not sent when the sheet was
   * read again, and still have what a person typed over an earlier number. */
  held: Record<string, Seen>;
}

export const MAX_ROWS = 2000;
export const MAX_NUMBERS = 100_000;

/** A row by what its code cells say. */
export const rowKey = (codes: readonly string[]): string => JSON.stringify(codes);

export const codesOf = (path: Path, outside: string): string[] =>
  path.map((code) => code ?? outside);

export const cellKey = (row: number, period: number): string => `${String(row)}:${String(period)}`;

/** The number that stood in a cell before a person changed it. */
export function seenAt(snapshot: Snapshot, row: number, period: number): Seen {
  return (
    snapshot.held[cellKey(row, period)] ?? {
      number: snapshot.numbers[row]?.[period] ?? 0,
      seq: snapshot.seq,
    }
  );
}

const NAMESPACE = "urn:horizon:excel:plan:1";

/** The snapshot as a custom XML part. Everything outside plain ASCII is escaped, since not every character that a name
 * can have is one of XML's. */
export function toXml(snapshot: Snapshot): string {
  const text = JSON.stringify(snapshot)
    .replace(/[^ -~]/g, (one) => `\\u${one.charCodeAt(0).toString(16).padStart(4, "0")}`)
    .replaceAll("&", "&amp;")
    .replaceAll("<", "&lt;")
    .replaceAll(">", "&gt;");
  return `<plan xmlns="${NAMESPACE}">${text}</plan>`;
}

const isRecord = (value: unknown): value is Record<string, unknown> =>
  typeof value === "object" && value !== null && !Array.isArray(value);
const isText = (value: unknown): value is string => typeof value === "string";
const isNumber = (value: unknown): value is number =>
  typeof value === "number" && Number.isFinite(value);
const isSeq = (value: unknown): value is number =>
  Number.isSafeInteger(value) && Number(value) >= 0;
const isDay = (value: unknown): value is string =>
  isText(value) && /^\d{4}-\d\d-\d\d$/.test(value) && !Number.isNaN(Date.parse(value));

function listOf<T>(value: unknown, is: (one: unknown) => one is T): T[] | undefined {
  return Array.isArray(value) && value.every(is) ? value : undefined;
}

function viewOf(value: unknown): View | undefined {
  if (!isRecord(value) || !isRecord(value.filters) || !Array.isArray(value.rows)) return undefined;
  const rows = value.rows.flatMap((one: unknown) =>
    isRecord(one)
      ? rowsOf(
          levelName({
            hierarchy: one.hierarchy as (typeof HIERARCHIES)[number],
            level: one.level as number,
          }),
        )
      : [],
  );
  if (rows.length === 0 || rows.length !== value.rows.length) return undefined;
  const filters: View["filters"] = {};
  for (const [name, codes] of Object.entries(value.filters)) {
    const named = listOf(codes, isText);
    if (rowsOf(name).length !== 1 || named === undefined || named.length === 0) return undefined;
    filters[name] = named;
  }
  const bucket: Bucket | undefined = BUCKETS.find((one) => one === value.bucket);
  const type: DemandType | undefined = DEMAND_TYPES.find((one) => one === value.type);
  if (
    (bucket === undefined && value.bucket !== undefined) ||
    (type === undefined && value.type !== undefined)
  )
    return undefined;
  return { rows, open: [], filters, bucket, type };
}

/** The snapshot in a part of the workbook; undefined for what is none, or not whole. */
export function fromXml(xml: string): Snapshot | undefined {
  const root = new DOMParser().parseFromString(xml, "application/xml").documentElement;
  if (root.namespaceURI !== NAMESPACE || root.localName !== "plan") return undefined;
  let found: unknown;
  try {
    found = JSON.parse(root.textContent);
  } catch {
    return undefined;
  }
  if (!isRecord(found) || !isText(found.planId) || !/^[\da-f-]{36}$/i.test(found.planId))
    return undefined;
  const view = viewOf(found.view);
  const codes = listOf(found.codes, isText);
  const titles = listOf(found.titles, isText);
  const periods = listOf(found.periods, isDay);
  const depth = view?.rows.length;
  const paths = listOf(
    found.paths,
    (one): one is Path =>
      Array.isArray(one) &&
      one.length === depth &&
      one.every((code) => code === null || isText(code)),
  );
  const numbers = listOf(
    found.numbers,
    (one): one is number[] =>
      Array.isArray(one) && one.length === periods?.length && one.every(isNumber),
  );
  const held: Snapshot["held"] = {};
  if (isRecord(found.held))
    for (const [key, seen] of Object.entries(found.held)) {
      if (!isRecord(seen) || !isNumber(seen.number) || !isSeq(seen.seq)) return undefined;
      held[key] = { number: seen.number, seq: seen.seq };
    }
  if (
    view === undefined ||
    codes?.length !== depth ||
    codes === undefined ||
    periods === undefined ||
    titles?.length !== periods.length ||
    paths === undefined ||
    numbers?.length !== paths.length ||
    !isText(found.outside) ||
    !isSeq(found.seq)
  )
    return undefined;
  return {
    planId: found.planId,
    view,
    outside: found.outside,
    codes,
    titles,
    periods,
    paths,
    numbers,
    seq: found.seq,
    held,
  };
}
