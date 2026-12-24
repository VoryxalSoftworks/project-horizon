import type { IntlShape } from "react-intl";

import type { BadgeTone } from "../../design-system";
import { catalogues, DEFAULT_LOCALE, type MessageId } from "../../i18n/locales";
import type { Member, Role } from "./api";

function known(prefix: string, name: string): MessageId | undefined {
  const id = `${prefix}.${name}`;
  return id in catalogues[DEFAULT_LOCALE] ? (id as MessageId) : undefined;
}

/** The message for a problem code of the API, or for the code a change ended with. */
export function errorMessage(code: string): MessageId {
  if (code === "precondition_failed") return "admin.error.member_changed";
  if (code === "tenant_not_found" || code === "organization_conflict")
    return "admin.error.change_not_made"; // nothing an admin can put right
  if (code === "identity_unavailable") return "admin.error.identity_provider_unavailable";
  return known("admin.error", code) ?? "admin.error.generic";
}

/** Every role that can be given, in the order of the permission matrix. */
export const ROLES: readonly Role[] = [
  "tenant-admin",
  "planning-admin",
  "demand-planner",
  "supply-planner",
  "contributor",
  "approver",
  "viewer",
];

export function isRole(name: string): name is Role {
  return (ROLES as readonly string[]).includes(name);
}

/** A role in words; one that this version does not know keeps its name. */
export function roleName(intl: IntlShape, role: string): string {
  const id = known("admin.role", role);
  return id === undefined ? role : intl.formatMessage({ id });
}

/** A member's state; an invitation past its time, at `now`, is `expired`. */
export function stateOf({ state, expires_at: expires }: Member, now: number): string {
  return state === "invited" && expires !== null && new Date(expires).getTime() <= now
    ? "expired"
    : state;
}

export function stateName(intl: IntlShape, state: string): string {
  const id = known("admin.state", state);
  return id === undefined ? state : intl.formatMessage({ id });
}

export function stateTone(state: string): BadgeTone {
  if (state === "active") return "success";
  if (state === "invited") return "accent";
  return state === "expired" ? "warning" : "neutral";
}
