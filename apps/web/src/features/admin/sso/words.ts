import type { IntlShape } from "react-intl";

import type { BadgeTone } from "../../../design-system";
import { catalogues, DEFAULT_LOCALE, type MessageId } from "../../../i18n/locales";
import { errorMessage as adminError } from "../messages";
import type { Connection, Domain } from "./api";
import { isProvider } from "./settings";

/** The message for a problem code of the API, or for the code a change ended with. */
export function errorMessage(code: string): MessageId {
  const id = `admin.sso.error.${code}`;
  return id in catalogues[DEFAULT_LOCALE] ? (id as MessageId) : adminError(code);
}

export function providerName(intl: IntlShape, provider: string): string {
  return isProvider(provider)
    ? intl.formatMessage({ id: `admin.sso.provider.${provider}` })
    : provider;
}

export interface Label {
  id: MessageId;
  tone: BadgeTone;
}

export function domainLabel({ state }: Domain): Label {
  if (state === "proven") return { id: "admin.sso.domain.proven", tone: "success" };
  if (state === "checking") return { id: "admin.sso.domain.checking", tone: "accent" };
  if (state === "removing") return { id: "admin.sso.domain.removing", tone: "warning" };
  return { id: "admin.sso.domain.pending", tone: "neutral" };
}

export function connectionLabel({ enabled, status }: Connection): Label {
  if (status === "running") return { id: "admin.sso.connection.running", tone: "accent" };
  if (status === "failed") return { id: "admin.sso.connection.failed", tone: "danger" };
  return enabled
    ? { id: "admin.sso.connection.on", tone: "success" }
    : { id: "admin.sso.connection.off", tone: "neutral" };
}
