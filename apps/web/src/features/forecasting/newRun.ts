/**
 * The values of a new forecast run, from the data it is made of. The API accepts a combination that cannot make a run
 * and only fails later, so the screen offers what this file works out and no field for the rest.
 *
 * Days are the API's, "2026-12-31", and count in UTC: a period is the same wherever the browser is.
 */
import type { components } from "@horizon/api-client-ts";

export type Bucket = "day" | "week" | "month";
export type RunRequest = components["schemas"]["RunStartRequest"];
type Grain = components["schemas"]["GrainOut"];
type Inventory = components["schemas"]["InventorySnapshotOut"];

/** What the data says: its kind of period, and the first day of its first and last ones. */
export interface History {
  bucket: Bucket;
  first: string;
  last: string;
}

interface Rule {
  /** Periods forecast in each test, between two tests, and held back at the end. */
  tested: number;
  /** The lead times that planners decide at: the error there chooses the models. */
  lag: [number, number];
  /** The most periods of history used: five years. */
  most: number;
  /** Periods in 3, 6 and 12 months. The API takes 260 at most, so days stop at 6 months. */
  ahead: Partial<Record<Months, number>>;
}

export type Months = 3 | 6 | 12;

/** Weeks as in docs/01-architecture/04-forecasting-engine.md §6 and §13; the others are the same in their own periods. */
export const RULES: Record<Bucket, Rule> = {
  week: { tested: 13, lag: [5, 13], most: 260, ahead: { 3: 13, 6: 26, 12: 52 } },
  month: { tested: 3, lag: [2, 3], most: 60, ahead: { 3: 3, 6: 6, 12: 12 } },
  day: { tested: 28, lag: [8, 28], most: 1825, ahead: { 3: 91, 6: 182 } },
};
const TESTS = 4;

const DAY = 86_400_000;
const text = (day: Date) => day.toISOString().slice(0, 10);

/** The first day of the period that holds `day`. Weeks start on Monday. */
export function startOf(day: string, bucket: Bucket): string {
  const at = new Date(day);
  if (bucket === "week") at.setUTCDate(at.getUTCDate() - ((at.getUTCDay() + 6) % 7));
  if (bucket === "month") at.setUTCDate(1);
  return text(at);
}

/** The first day of the period `count` periods after the one that starts on `start`. */
export function later(start: string, count: number, bucket: Bucket): string {
  const at = new Date(start);
  if (bucket === "month") at.setUTCMonth(at.getUTCMonth() + count);
  else at.setUTCDate(at.getUTCDate() + count * (bucket === "week" ? 7 : 1));
  return text(at);
}

/** Periods from the one that starts on `from` to the one that starts on `to`, which is not counted. */
export function between(from: string, to: string, bucket: Bucket): number {
  const [start, end] = [new Date(from), new Date(to)];
  if (bucket === "month")
    return (
      (end.getUTCFullYear() - start.getUTCFullYear()) * 12 + end.getUTCMonth() - start.getUTCMonth()
    );
  return Math.round((end.getTime() - start.getTime()) / (bucket === "week" ? 7 * DAY : DAY));
}

/** The user's day, where they are. */
export function today(now = new Date()): string {
  return text(new Date(Date.UTC(now.getFullYear(), now.getMonth(), now.getDate())));
}

/**
 * The first periods to offer: the one right after the data and, when the data is older, the current one. The current
 * period is never history, since a part of it would look like a drop. A gap takes the last periods of the last test, so
 * after one that leaves less than half of the lead times to measure the error at, the current period is not offered.
 */
export function firstPeriods({ bucket, last }: History, day = today()): [string, ...string[]] {
  const current = startOf(day, bucket);
  const next = later(startOf(last, bucket), 1, bucket);
  if (next >= current) return [current];
  const [from, to] = RULES[bucket].lag;
  return between(next, current, bucket) <= (to - from + 1) / 2 ? [next, current] : [next];
}

export interface Setup {
  /** Periods of history used, those held back for the last test included. */
  window: number;
  tests: number;
}

/** How a run from `asOf` uses the history and how often it is tested; or how many periods the history lacks. */
export function setupOf({ bucket, first }: History, asOf: string): Setup | { lacking: number } {
  const { tested, most } = RULES[bucket];
  const window = Math.min(most, between(startOf(first, bucket), asOf, bucket));
  // Before the first test there is a period at least, and after the last one the periods held back.
  const spare = window - 1 - 2 * tested;
  if (spare < 0) return { lacking: -spare };
  return { window, tests: Math.min(TESTS, Math.floor(spare / tested) + 1) };
}

/** Balances with something in them. */
export type Balances = Inventory & { first_day: string; last_day: string };

/**
 * The newest stock balances that a run of this data can use, of `inventory` with the newest first. A run finds the
 * balance of a series by its item and, when the data has locations, its location. It reads the balances of the
 * history it uses only, so some must be from it. Their kind of period may be another (04-forecasting-engine.md §4).
 */
export function balancesFor(
  { keys }: Grain,
  { bucket, first }: History,
  asOf: string,
  inventory: Inventory[],
): Balances | undefined {
  const needed = ["item_code", ...(keys.includes("location_code") ? ["location_code"] : [])];
  const longest = later(asOf, -RULES[bucket].most, bucket);
  const start = first > longest ? first : longest;
  const fitting = inventory.filter(
    (one): one is Balances =>
      needed.every((key) => one.grain.keys.includes(key)) &&
      one.first_day !== null &&
      one.last_day !== null &&
      one.first_day < asOf &&
      one.last_day >= start,
  );
  const [newest] = fitting;
  if (newest === undefined) return undefined;
  // Two of a grain committed at the same moment can be listed in either order: the version says which is newer.
  const line = ({ grain }: Balances) => `${grain.bucket} ${[...grain.keys].sort().join()}`;
  return fitting
    .filter((one) => line(one) === line(newest))
    .sort((one, other) => other.version - one.version)[0];
}

export function requestOf(
  snapshotId: string,
  bucket: Bucket,
  asOf: string,
  horizon: number,
  { window, tests }: Setup,
  inventoryId?: string,
): RunRequest {
  const { tested, lag } = RULES[bucket];
  return {
    snapshot_id: snapshotId,
    ...(inventoryId === undefined ? {} : { inventory_snapshot_id: inventoryId }),
    scope: "default",
    as_of: asOf,
    horizon,
    window,
    backtest: { horizon: tested, step: tested, decision_lag: lag, origins: tests },
  };
}
