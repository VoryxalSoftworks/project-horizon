/** The measures of a simulated policy in words: each value, and its difference to the current policy. */
import type { IntlShape } from "react-intl";
import type { Formatters } from "@horizon/web-kit/lib";

import type { PolicyResult, SimulationGroup } from "./simulations";

export const MEASURES = [
  "cycle_service_level",
  "fill_rate",
  "average_inventory_value",
  "orders",
  "stockout_days",
] as const;
export type Measure = (typeof MEASURES)[number];

type Kind = "share" | "value" | "count";
const KINDS: Record<Measure, Kind> = {
  cycle_service_level: "share",
  fill_rate: "share",
  average_inventory_value: "value",
  orders: "count",
  stockout_days: "count",
};
const DECIMALS: Record<Kind, number> = { share: 1, value: 2, count: 0 };
const NOISE = 1e-9; // what is left of two equal numbers that were worked out apart

/** The value; undefined where there was nothing to divide by. */
export function valueOf(
  { number }: Formatters,
  measure: Measure,
  result: PolicyResult,
): string | undefined {
  const value = result[measure];
  if (value === null) return undefined;
  const kind = KINDS[measure];
  const digits = DECIMALS[kind];
  return number(value, {
    ...(kind === "share" && { style: "percent" }),
    minimumFractionDigits: digits,
    maximumFractionDigits: digits,
  });
}

/** Why there is no value. */
export function missing(
  intl: IntlShape,
  measure: Measure,
  { item_locations, unpriced }: SimulationGroup,
): string {
  if (measure === "cycle_service_level")
    return intl.formatMessage({ id: "simulations.missing.receipts" });
  return intl.formatMessage({
    id: unpriced === item_locations ? "simulations.missing.cost" : "simulations.missing.other",
  });
}

export interface Difference {
  /** Next to the value: "+2.1 pp". */
  short: string;
  /** For a screen reader: "2.1 percentage points above the current policy". */
  long: string;
}

/** The difference that the API gives, which is not that of the rounded values; undefined where it has none. */
export function differenceOf(
  intl: IntlShape,
  measure: Measure,
  result: PolicyResult,
): Difference | undefined {
  const given = result.against_current?.[measure];
  if (given === undefined || given === null) return undefined;
  const kind = KINDS[measure];
  const amount = kind === "share" ? given * 100 : given;
  if (Math.abs(amount) < NOISE) {
    const same = intl.formatMessage({ id: "simulations.difference.none" });
    return { short: same, long: same };
  }
  const digits = DECIMALS[kind];
  const least = 10 ** -digits;
  const options = { minimumFractionDigits: digits, maximumFractionDigits: digits };
  const unit = kind === "share" ? "points" : "other";
  if (Math.abs(amount) < least / 2) {
    const values = { least: intl.formatNumber(least, options), unit };
    return {
      short: intl.formatMessage({ id: "simulations.difference.under" }, values),
      long: intl.formatMessage({ id: "simulations.difference.underLong" }, values),
    };
  }
  return {
    short: intl.formatMessage(
      { id: "simulations.difference.short" },
      { amount: intl.formatNumber(amount, { ...options, signDisplay: "always" }), unit },
    ),
    long: intl.formatMessage(
      { id: "simulations.difference.long" },
      {
        amount: intl.formatNumber(Math.abs(amount), options),
        unit,
        side: amount > 0 ? "above" : "below",
      },
    ),
  };
}
