/** Edits of a plan's numbers (05-planning-engine §3 to §5): what a cell of the grid stands for, what a person typed, and
 * the calls behind the screens. */
import type { components } from "@horizon/api-client-ts";
import { ApiError, body, type Page } from "@horizon/web-kit/lib";

import { api } from "../../api/client";
import { rowsOf, type Bucket, type Path, type View } from "./view";

export type Edit = components["schemas"]["AdjustmentOut"];
export type CarriedEdit = components["schemas"]["CarriedAdjustmentOut"];
export type Preview = components["schemas"]["PreviewOut"];
export type Rule = components["schemas"]["Rule"];
/** A forecast is by day, week or month: quarters are only for columns. */
export type PlanBucket = Exclude<Preview["bucket"], "quarter">;
type Change = components["schemas"]["PreviewIn"];

/** The numbers that an edit is about: some series, in some periods. */
export type Cell = Pick<Change, "scope" | "first" | "last" | "demand_type">;

/** How an edit is shared between its series. */
export interface Share {
  rule: Rule;
  /** Of the rule `reference`: the plan's own periods before it to look at. Undefined: a year. */
  periods?: number;
}

/** The ways to share a total, in the order they are offered. */
export const RULES: readonly Rule[] = ["proportional", "equal", "reference"];

/** How many of the plan's periods to look back at; the last is a year, the most that the API takes. */
export const WINDOWS: Record<PlanBucket, readonly number[]> = {
  day: [28, 91, 182, 365],
  week: [4, 13, 26, 52],
  month: [3, 6, 12],
};
export const yearOf = (bucket: PlanBucket): number => Math.max(...WINDOWS[bucket]);

/** Something that an edit does and that its author may not expect. */
export interface Surprise {
  kind: "rest" | "lost" | "equal" | "history" | "statistical" | "gained";
  /** Series. */
  count: number;
  /** It takes numbers away, or nobody chose it: it is confirmed on its own. */
  serious: boolean;
}

/** What to warn of before a total is set. */
export function surprisesOf(preview: Preview, { rule }: Share): Surprise[] {
  const found: Surprise[] = [];
  const { basis, locked, series_to_zero: lost, series_from_zero: gained } = preview;
  // Just what the locked cells have: that is why the others are left with nothing, however it is shared.
  if (lost > 0 && locked > 0 && preview.after <= locked)
    found.push({ kind: "rest", count: lost, serious: true });
  else if (lost > 0 && preview.after > 0) found.push({ kind: "lost", count: lost, serious: true });
  if (rule !== "proportional") {
    if (gained > 0) found.push({ kind: "gained", count: gained, serious: false });
  } else if (basis !== "consensus")
    found.push({ kind: basis, count: gained, serious: basis === "equal" });
  return found;
}

/** The most that the API takes: above it, a number no longer tells one unit from the next. */
const LARGEST = 1e15;

const DAYS: Record<Bucket, (start: Date) => Date> = {
  week: (start) => new Date(start.getTime() + 6 * 86_400_000),
  month: (start) => new Date(Date.UTC(start.getUTCFullYear(), start.getUTCMonth() + 1, 0)),
  quarter: (start) => new Date(Date.UTC(start.getUTCFullYear(), start.getUTCMonth() + 3, 0)),
};

/** The last day of a column's period. The forecast's own periods are known by the day they start on. */
function endOf(start: string, bucket: Bucket | undefined): string {
  if (bucket === undefined) return start;
  return DAYS[bucket](new Date(`${start}T00:00:00Z`))
    .toISOString()
    .slice(0, 10);
}

/** What a row adds up to in all the periods of the view, and the days that they go from and to. */
export function rowOf(view: View, path: Path, periods: readonly string[]) {
  const [first = "", last = first] = [periods[0], periods.at(-1)];
  const { scope, demand_type } = cellOf(view, path, first);
  return {
    cell: { scope, demand_type, first: view.first, last: view.last } satisfies Cell,
    first: view.first !== undefined && view.first > first ? view.first : first,
    last: cellOf(view, path, last).last ?? last,
  };
}

/** What the cell of a row and a column adds up: the series inside the row that pass the view's filters, in the
 * column's periods that the view shows. */
export function cellOf(view: View, path: Path, start: string): Cell {
  const inRow = path.flatMap((code, place) => {
    const level = view.rows[place];
    // A node is inside one node of each level above it: naming those says nothing more.
    const named = path.some(
      (one, deeper) =>
        deeper > place && one !== null && view.rows[deeper]?.hierarchy === level?.hierarchy,
    );
    return level === undefined || named ? [] : [{ ...level, codes: [code] }];
  });
  const filters = Object.entries(view.filters).flatMap(([name, codes]) =>
    rowsOf(name).map((level) => ({ ...level, codes })),
  );
  const end = endOf(start, view.bucket);
  return {
    scope: [...inRow, ...filters],
    first: view.first !== undefined && view.first > start ? view.first : start, // days compare as text
    last: view.last !== undefined && view.last < end ? view.last : end,
    demand_type: view.type,
  };
}

/** The number in a text, as the locale of `sample` writes them; undefined for what is none. `sample`: the parts of
 * 12345.6. A separator in the wrong place is never guessed: "1.5" is no number where the point parts thousands. */
export function readNumber(text: string, sample: Intl.NumberFormatPart[]): number | undefined {
  const mark = (type: string) =>
    `\\${sample.find((part) => part.type === type)?.value ?? (type === "group" ? "," : ".")}`;
  const written = new RegExp(
    `^(\\d+|[1-9]\\d{0,2}(?:${mark("group")}\\d{3})+)(?:${mark("decimal")}(\\d+))?$`,
  );
  const found = written.exec(text.trim());
  if (found === null) return undefined;
  const [, whole = "", decimals = "0"] = found;
  const value = Number(`${whole.replace(/\D/g, "")}.${decimals}`);
  return value <= LARGEST ? value : undefined;
}

/** Whether an event of the log can change a number: a lock and an unlock never do, and are not undone. */
export const moves = ({ operation }: Edit): boolean =>
  operation !== "lock" && operation !== "unlock";

/** The edits that an undo took back, by `seq`; with `started`, also those that one is taking back now. An undo that was
 * itself undone counts no more. */
export function undone(edits: readonly Edit[], started = false): ReadonlySet<number> {
  const gone = new Set<number>();
  for (const edit of [...edits].sort((one, other) => other.seq - one.seq))
    if (
      moves(edit) &&
      edit.undoes !== null &&
      (edit.status === "applied" || (started && edit.status === "pending")) &&
      !gone.has(edit.seq)
    )
      gone.add(edit.undoes);
  return gone;
}

/** Failures after which the edit may have been made all the same: the answer was lost, or only its start failed. */
const MAYBE_MADE = new Set([
  "unreachable",
  "unexpected",
  "internal_error",
  "workflows_unavailable",
  "idempotency_key_in_use",
]);

export const maybeMade = (code: string): boolean => MAYBE_MADE.has(code);

const shared = ({ rule, periods }: Share) => ({
  rule,
  ...(rule === "reference" && periods !== undefined ? { reference_periods: periods } : {}),
});

export function previewTotal(
  planId: string,
  cell: Cell,
  value: number,
  share: Share,
): Promise<Preview> {
  return body(
    api.POST("/v1/plan-versions/{plan_version_id}/adjustments:preview", {
      params: { path: { plan_version_id: planId } },
      body: { ...cell, operation: "set_total", ...shared(share), value },
    }),
  );
}

/** Sent again with the same key and the same reason, it is made once. `baseSeq`: the `seq` of the numbers seen. */
export function setTotal(
  planId: string,
  cell: Cell,
  value: number,
  share: Share,
  baseSeq: number,
  reason: string,
  key: string,
): Promise<Edit> {
  return body(
    api.POST("/v1/plan-versions/{plan_version_id}/adjustments", {
      params: { path: { plan_version_id: planId }, header: { "Idempotency-Key": key } },
      body: {
        ...cell,
        operation: "set_total",
        ...shared(share),
        value,
        base_seq: baseSeq,
        reason,
      },
    }),
  );
}

export function undoEdit(planId: string, id: string, reason: string, key: string): Promise<Edit> {
  return body(
    api.POST("/v1/plan-versions/{plan_version_id}/adjustments/{adjustment_id}:undo", {
      params: {
        path: { plan_version_id: planId, adjustment_id: id },
        header: { "Idempotency-Key": key },
      },
      body: { reason },
    }),
  );
}

/** Whether locks have any of the cells of the edit. */
export const meetsLocks = (preview: Preview): boolean =>
  preview.series_locked + preview.series_partly_locked > 0;

/** The lowest total that the locked cells leave, of a total refused for being under it; undefined for another
 * refusal. */
export function lowestOf(error: unknown): number | undefined {
  if (!(error instanceof ApiError) || error.code !== "locks_exceed_total") return undefined;
  const locked = (error.problem as { locked?: number } | undefined)?.locked;
  // Up, to what the screen shows: rounded down, it would be refused again.
  return locked === undefined ? undefined : Math.ceil(locked * 100 - 1e-6) / 100;
}

/** The edits that a refused undo has to wait for, the newest first. */
export function standingOn(error: unknown): Edit[] {
  if (!(error instanceof ApiError) || error.code !== "adjustment_built_on") return [];
  return (error.problem as { adjustments?: Edit[] } | undefined)?.adjustments ?? [];
}

export function listEdits(planId: string, cursor?: string): Promise<Page<Edit>> {
  return body(
    api.GET("/v1/plan-versions/{plan_version_id}/adjustments", {
      params: { path: { plan_version_id: planId }, query: { limit: 50, cursor } },
    }),
  );
}

/** Of the edits that came from an earlier version: those that failed, or add more or less than there by over 10 %, the
 * API's own threshold. Refused with `adjustments_pending` until all of them have ended. */
export function listCarried(planId: string, cursor?: string): Promise<Page<CarriedEdit>> {
  return body(
    api.GET("/v1/plan-versions/{plan_version_id}/carried-adjustments", {
      params: { path: { plan_version_id: planId }, query: { limit: 50, cursor } },
    }),
  );
}
