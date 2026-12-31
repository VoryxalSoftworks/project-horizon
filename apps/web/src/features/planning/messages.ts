import type { IntlShape } from "react-intl";

import type { MessageId } from "../../i18n/locales";
import { maybeMade, type Edit } from "./edits";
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
  "scope_locked",
  "locks_exceed_total",
  "too_many_locks",
  "adjustment_built_on",
  "adjustments_pending",
  "demand_review_open",
  "plan_in_sop_cycle",
] as const;

/** The message for an API problem code; codes without their own message get the generic one. */
export function errorMessage(code: string): MessageId {
  const known = ERRORS.find((one) => one === code);
  return known === undefined ? "planning.error.generic" : `planning.error.${known}`;
}

const COMMENT_ERRORS = [
  "comment_not_found",
  "adjustment_not_found",
  "unknown_mention",
  "invalid_comment",
  "too_many_comments",
  "forbidden",
] as const;

/** The same, where comments are read and written. */
export function commentError(code: string): MessageId {
  const known = COMMENT_ERRORS.find((one) => one === code);
  return known === undefined ? errorMessage(code) : `planning.comment.error.${known}`;
}

/** The same, where a comment is deleted. */
export function deleteError(code: string): MessageId {
  if (code === "forbidden") return "planning.comment.delete.forbidden";
  return maybeMade(code) ? "planning.comment.delete.unknown" : errorMessage(code);
}

const REVIEW_ERRORS = ["invalid_demand_review", "unknown_review_owner", "forbidden"] as const;

/** The same, where a demand review is set and signed off. */
export function reviewError(code: string): MessageId {
  const known = REVIEW_ERRORS.find((one) => one === code);
  if (known !== undefined) return `planning.review.error.${known}`;
  return maybeMade(code) ? "planning.error.outcome_unknown" : errorMessage(code);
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

const REFUSALS: Record<string, MessageId | undefined> = {
  nothing_to_spread: "planning.error.nothing_to_spread",
  invalid_adjustment: "planning.error.invalid_adjustment",
  scope_locked: "planning.error.scope_locked",
  locks_exceed_total: "planning.error.locks_exceed_total",
  periods_gone: "planning.carried.periodsGone",
  demand_type_required: "planning.carried.demandTypeRequired",
};

/** Why an edit that was accepted changed nothing in the end. */
export function refusalMessage(
  edit: Pick<Edit, "error_code" | "carried_from"> & Partial<Pick<Edit, "rule">>,
): MessageId {
  if (edit.error_code === "nothing_to_spread" && edit.rule === "reference")
    return edit.carried_from === null
      ? "planning.edits.nothingSold"
      : "planning.carried.nothingSold";
  // On another forecast, the series of an earlier version's edit can also be gone.
  if (edit.error_code === "nothing_to_spread" && edit.carried_from !== null)
    return "planning.carried.nothingToSpread";
  return REFUSALS[edit.error_code ?? ""] ?? "planning.edits.notApplied";
}
