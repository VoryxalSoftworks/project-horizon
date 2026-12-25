import type { IntlShape } from "react-intl";

import { catalogues, DEFAULT_LOCALE, type MessageId } from "../../i18n/locales";
import type { Notification } from "./api";

/** The message for an API problem code; codes without their own message get the generic one. */
export function errorMessage(code: string): MessageId {
  switch (code) {
    case "unauthenticated":
      return "notifications.error.unauthenticated";
    case "unreachable":
      return "notifications.error.unreachable";
    default:
      return "notifications.error.generic";
  }
}

/** What happened, in words. A kind that a newer API has and this version does not keeps its name. */
export function kindName(intl: IntlShape, kind: Notification["kind"]): string {
  const id: MessageId = `notifications.kind.${kind}`; // does not compile when a kind has no words
  return id in catalogues[DEFAULT_LOCALE] ? intl.formatMessage({ id }) : kind;
}
