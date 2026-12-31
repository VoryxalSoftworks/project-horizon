import type { IntlShape } from "react-intl";
import type { BadgeTone } from "@horizon/web-kit/design-system";

import { catalogues, DEFAULT_LOCALE, type MessageId } from "../../i18n/locales";
import type { RunState } from "./state";

/** The message for an API problem code; codes without their own message get the generic one. */
export function errorMessage(code: string): MessageId {
  switch (code) {
    case "run_not_found":
      return "review.error.run_not_found";
    case "run_not_projected":
      return "review.error.run_not_projected";
    case "serving_unavailable":
      return "review.error.serving_unavailable";
    case "series_not_found":
      return "review.error.series_not_found";
    case "export_too_large":
      return "review.error.export_too_large";
    case "export_timeout":
      return "review.error.export_timeout";
    case "invalid_run_request":
      return "forecast.error.invalid_run_request";
    case "run_limit_reached":
      return "forecast.error.run_limit_reached";
    case "too_many_series":
      return "forecast.error.too_many_series";
    case "demand_snapshot_not_found":
      return "forecast.error.demand_snapshot_not_found";
    case "inventory_snapshot_not_found":
      return "forecast.error.inventory_snapshot_not_found";
    case "workflows_unavailable":
      return "forecast.error.workflows_unavailable";
    case "unauthenticated":
      return "review.error.unauthenticated";
    case "unreachable":
      return "review.error.unreachable";
    default:
      return "review.error.generic";
  }
}

/** Why a run failed, for the person who can do something about it; any other reason is for support to look into. */
export function reasonMessage(code: string | null): MessageId | undefined {
  switch (code) {
    case "history_too_short":
      return "forecast.reason.history_too_short";
    case "too_many_series":
      return "forecast.reason.too_many_series";
    case "run_timed_out":
      return "forecast.reason.run_timed_out";
    case "run_lost":
      return "forecast.reason.run_lost";
    default:
      return undefined;
  }
}

/** Where a run is, in words. */
export function stateMessage(state: RunState): MessageId {
  return `forecast.state.${state}`;
}

export function stateTone(state: RunState): BadgeTone {
  if (state === "published") return "success";
  if (state === "failed") return "danger";
  return state === "running" || state === "publishing" ? "accent" : "neutral";
}

/** What a series can be of, such as an item or a location, in words; a new one keeps its name. */
export function keyName(intl: IntlShape, key: string): string {
  const id = `data.column.${key}`;
  return id in catalogues[DEFAULT_LOCALE] ? intl.formatMessage({ id: id as MessageId }) : key;
}
