/** The calls of the support access screen. Each returns the body or throws an `ApiError`. */
import type { components } from "@horizon/api-client-ts";
import { body, type Page } from "@horizon/web-kit/lib";

import { api } from "../../../api/client";
import type { MessageId } from "../../../i18n/locales";
import { errorMessage } from "../messages";

export type SupportAccess = components["schemas"]["SupportAccessOut"];
/** What a tenant admin can do: answer a request that waits, or end an open access. */
export type Step = "approve" | "decline" | "end";

/** What support sees, by the version of the list that has it first. An approval names the newest version here: the one
 * whose lines this app showed. A server that knows a longer list does not add to it. */
export const SEES = {
  runs: 1,
  loads: 1,
  plans: 2,
  schedules: 2,
  settings: 2,
  connections: 2,
  webhooks: 2,
  numbers: 3,
} as const;
export const LIST_VERSION = 3;

const PAGE = 50;

/** What the Horizon team asked for, the newest first. */
export function listAccesses(cursor?: string): Promise<Page<SupportAccess>> {
  return body(api.GET("/v1/support-accesses", { params: { query: { limit: PAGE, cursor } } }));
}

/** Takes the step once: a repeated one is refused, since the access has moved on. */
export function take(step: Step, id: string): Promise<SupportAccess> {
  const params = { params: { path: { access_id: id } } };
  switch (step) {
    case "approve":
      return body(
        api.POST("/v1/support-accesses/{access_id}:approve", {
          ...params,
          body: { list_version: LIST_VERSION },
        }),
      );
    case "decline":
      return body(api.POST("/v1/support-accesses/{access_id}:decline", params));
    case "end":
      return body(api.POST("/v1/support-accesses/{access_id}:end", params));
  }
}

/** The message for a problem code of these calls. */
export function supportError(code: string): MessageId {
  switch (code) {
    case "support_access_wrong_state":
    case "support_access_not_found":
      return "admin.support.error.moved";
    case "unreachable":
    case "unexpected":
    case "internal_error":
      return "admin.support.error.unknown"; // it may have been taken: the list, read again, says
    default:
      return errorMessage(code);
  }
}
