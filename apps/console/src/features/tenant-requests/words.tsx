/** The words for how a request for a tenant goes. */
import { useIntl } from "react-intl";
import { Badge, type BadgeTone } from "@horizon/web-kit/design-system";
import type { ApiError } from "@horizon/web-kit/lib";

import { known, type MessageId } from "../../i18n/locales";
import type { TenantRequest } from "./api";

/** Why a request was not recorded. */
export function askError(code: string): MessageId {
  return known("tenantRequests.error", code) ?? "tenantRequests.error.generic";
}

/** Why a request did not work, in words; a reason that this version does not know is an unexpected one. */
export function reasonText(reason: string): MessageId {
  return known("tenantRequests.reason", reason) ?? "tenantRequests.reason.unexpected";
}

const tones: Record<TenantRequest["state"], BadgeTone> = {
  waiting: "neutral",
  creating: "neutral",
  done: "success",
  failed: "danger",
};

export function RequestState({ state }: { state: TenantRequest["state"] }) {
  const intl = useIntl();
  return (
    <Badge tone={tones[state]}>{intl.formatMessage({ id: `tenantRequests.state.${state}` })}</Badge>
  );
}

/** The code of an answer to a request. One that did not come from the service itself may have come after it was
 * recorded, so it is `unknown`. */
export function codeOf({ code, problem }: ApiError): string {
  const { status } = (problem ?? {}) as { status?: unknown };
  return typeof status === "number" && status >= 400 && status < 500 ? code : "unknown";
}
