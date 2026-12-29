import type { IntlShape } from "react-intl";
import type { BadgeTone } from "@horizon/web-kit/design-system";

import { catalogues, DEFAULT_LOCALE, type MessageId } from "../../i18n/locales";
import type { Formatters } from "../../lib/format";
import type { StockState } from "./api";
import type { Reason } from "./purchases";

function known(prefix: string, name: string): MessageId | undefined {
  const id = `${prefix}.${name}`;
  return id in catalogues[DEFAULT_LOCALE] ? (id as MessageId) : undefined;
}

/** The message for a problem code of the API. */
export function errorMessage(code: string): MessageId {
  return known("inventory.error", code) ?? "inventory.error.generic";
}

/** The same on the screens of purchases. */
export function purchaseError(code: string): MessageId {
  return known("purchases.error", code) ?? errorMessage(code);
}

export function stateName(intl: IntlShape, state: StockState): string {
  return intl.formatMessage({ id: `inventory.state.${state}` });
}

/** Why an item-location has no levels, in words; a reason this app does not know is still said to be one. */
export function reasonMessage(uncomputed: string | null): MessageId {
  return known("inventory.reason", uncomputed ?? "") ?? "inventory.reason.other";
}

const TONES: Record<StockState, BadgeTone> = {
  out_of_stock: "danger",
  at_risk: "warning",
  excess: "accent",
  healthy: "success",
  no_balance: "neutral",
  no_levels: "neutral",
};

export function stateTone(state: StockState): BadgeTone {
  return TONES[state];
}

/** "12.5 days": to a tenth, which is more than a forecast knows. */
export function daysOf(intl: IntlShape, days: number): string {
  return intl.formatMessage({ id: "inventory.days" }, { days: Math.round(days * 10) / 10 });
}

export function reasonName(intl: IntlShape, reason: Reason): string {
  return intl.formatMessage({ id: `purchases.reason.${reason}` });
}

/** A quantity to buy, a minimum or a lot: every decimal that the API keeps, since it is what is ordered. */
export function unitsOf({ number }: Formatters, value: number): string {
  return number(value, { maximumFractionDigits: 6 });
}

/** The same on the screens of the policy simulations. */
export function simulationError(code: string): MessageId {
  return known("simulations.error", code) ?? errorMessage(code);
}

/** Why a simulation failed, and what to do about it. */
export function simulationFailure(code: string): MessageId {
  return known("simulations.failed", code) ?? "simulations.failed.simulation_failed";
}

/** Why item-locations were left out of a simulation; a reason this app does not know is still said to be one. */
export function skippedMessage(reason: string): MessageId {
  return known("simulations.skipped", reason) ?? "simulations.skipped.other";
}
