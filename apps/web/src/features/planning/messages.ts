import type { IntlShape } from "react-intl";

import type { MessageId } from "../../i18n/locales";
import type { Level, Levels } from "./view";

const ERRORS = [
  "plan_version_not_found",
  "run_not_published",
  "run_not_found",
  "replaced_plan_changed",
  "outcome_unknown",
  "idempotency_key_in_use",
  "invalid_grid_query",
  "demand_type_required",
  "grid_not_ready",
  "grid_load_failed",
  "serving_busy",
  "serving_unavailable",
  "workflows_unavailable",
  "rate_limited",
  "unauthenticated",
  "forbidden",
  "unreachable",
  "nothing_to_spread",
  "invalid_adjustment",
  "adjustment_built_on",
  "adjustments_pending",
] as const;

/** The message for an API problem code; codes without their own message get the generic one. */
export function errorMessage(code: string): MessageId {
  const known = ERRORS.find((one) => one === code);
  return known === undefined ? "planning.error.generic" : `planning.error.${known}`;
}

const STATUSES = ["draft", "in_review", "published", "superseded", "frozen"] as const;

/** A plan version's status, in words; one this app does not know, as the API writes it. */
export function statusName(intl: IntlShape, status: string): string {
  const known = STATUSES.find((one) => one === status);
  return known === undefined ? status : intl.formatMessage({ id: `planning.status.${known}` });
}

/** "Product: Category", or "Product: Items" where the hierarchy has no name for its level. */
export function levelLabel(intl: IntlShape, { hierarchy, level }: Level, levels: Levels): string {
  const name = levels[hierarchy].find((one) => one.level === level)?.name;
  return intl.formatMessage(
    { id: "planning.level" },
    {
      hierarchy: intl.formatMessage({ id: `planning.hierarchy.${hierarchy}` }),
      level: name ?? intl.formatMessage({ id: `planning.members.${hierarchy}` }),
    },
  );
}

const REFUSALS = ["nothing_to_spread", "invalid_adjustment"] as const;

/** Why an edit that was accepted changed nothing in the end. */
export function refusalMessage(code: string | null): MessageId {
  const known = REFUSALS.find((one) => one === code);
  return known === undefined ? "planning.edits.notApplied" : `planning.error.${known}`;
}
