import type { IntlShape } from "react-intl";
import type { BadgeTone } from "@horizon/web-kit/design-system";

import { catalogues, DEFAULT_LOCALE, type MessageId } from "../../i18n/locales";
import type { Copy, Person } from "./api";

function known(prefix: string, name: string): MessageId | undefined {
  const id = `${prefix}.${name}`;
  return id in catalogues[DEFAULT_LOCALE] ? (id as MessageId) : undefined;
}

/** The message for a problem code of the API. */
export function supplierError(code: string): MessageId {
  return known("suppliers.error", code) ?? "suppliers.error.generic";
}

/** Why a copy could not be prepared. */
export function copyFailure(code: string | null): MessageId {
  return known("suppliers.failed", code ?? "") ?? "suppliers.failed.preparation_failed";
}

export const PERSON_TONES: Record<Person["state"], BadgeTone> = {
  inviting: "neutral",
  invited: "accent",
  active: "success",
  ended: "neutral",
  failed: "danger",
};

export const COPY_TONES: Record<Copy["status"], BadgeTone> = {
  preparing: "neutral",
  ready: "accent",
  failed: "danger",
  open: "success",
  replaced: "neutral",
  withdrawn: "neutral",
};

/** Who did something: the reader, an address, or somebody whose address the reader may not see. */
export function whoDid(
  intl: IntlShape,
  id: string | null,
  reader: string,
  addresses: ReadonlyMap<string, string>,
): string {
  if (id === reader) return intl.formatMessage({ id: "suppliers.you" });
  return (
    (id === null ? undefined : addresses.get(id)) ?? intl.formatMessage({ id: "suppliers.other" })
  );
}
