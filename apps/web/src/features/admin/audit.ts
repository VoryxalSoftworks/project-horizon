/** The filters of the audit log, as the address holds them. Days are the reader's: from midnight to midnight where the
 * browser is. */
import type { components } from "@horizon/api-client-ts";

import { api } from "../../api/client";
import { body, type Page } from "../../lib/apiError";

export type AuditEvent = components["schemas"]["AuditEventOut"];

export interface AuditFilter {
  /** The first and the last day, "2026-12-31". */
  from?: string;
  to?: string;
  action?: string;
  /** The id of who did it. */
  actor?: string;
  /** The id of what was changed. */
  target?: string;
}

const PAGE = 50;
const ACTION = /^[a-z]+(_[a-z]+)*\.[a-z]+(_[a-z]+)*$/; // as the API takes it (backend: core/auditing.py)

/** The start of a day, `later` days after it; undefined for what is no day from 2000 on, which the API refuses. */
export function startOf(day: string, later = 0): Date | undefined {
  const parts = /^(20\d\d)-(\d\d)-(\d\d)$/.exec(day);
  if (parts === null) return undefined;
  const [year, month, date] = parts.slice(1).map(Number) as [number, number, number];
  const start = new Date(year, month - 1, date);
  if (start.getMonth() !== month - 1) return undefined; // 31 February
  return new Date(year, month - 1, date + later); // not 24 hours: a day can have 23 or 25
}

/** What the address says, without what the API would refuse. */
export function filterOf(search: Record<string, unknown>): AuditFilter {
  const text = (name: string) => {
    const value = search[name];
    const given = typeof value === "number" ? String(value) : value; // the router reads "42" as a number
    return typeof given === "string" && given !== "" && given.length <= 255 ? given : undefined;
  };
  const day = (name: string) => {
    const value = text(name);
    return value !== undefined && startOf(value) !== undefined ? value : undefined;
  };
  const action = text("action");
  const filter: AuditFilter = {
    from: day("from"),
    to: day("to"),
    action: action !== undefined && ACTION.test(action) ? action : undefined,
    actor: text("actor"),
    target: text("target"),
  };
  return Object.fromEntries(Object.entries(filter).filter(([, value]) => value !== undefined));
}

/** The tenant's audit log, the newest first. */
export function listEvents(filter: AuditFilter, cursor?: string): Promise<Page<AuditEvent>> {
  const { from, to, action, actor, target } = filter;
  return body(
    api.GET("/v1/audit-events", {
      params: {
        query: {
          limit: PAGE,
          cursor,
          from: from === undefined ? undefined : startOf(from)?.toISOString(),
          to: to === undefined ? undefined : startOf(to, 1)?.toISOString(), // the API's is exclusive
          action,
          actor_id: actor,
          target_id: target,
        },
      },
    }),
  );
}
