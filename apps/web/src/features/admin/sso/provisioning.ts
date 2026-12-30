/** The calls and words of the directory's card. Each call throws an `ApiError` when the API refuses it. */
import type { components } from "@horizon/api-client-ts";
import { body, type Page } from "@horizon/web-kit/lib";

import { api } from "../../../api/client";
import { catalogues, DEFAULT_LOCALE, type MessageId } from "../../../i18n/locales";
import { createKey } from "../apiKeys";

export type ProvisioningKeys = components["schemas"]["ProvisioningKeysOut"];
export type ProvisioningKey = components["schemas"]["ProvisioningKeyOut"];
export type People = components["schemas"]["ProvisionedPeopleOut"];
export type PersonWithAccess = components["schemas"]["PersonWithAccessOut"];

export const MOST_KEYS = 2; // that work at a time

/** Where the provider sends its requests. The API is on the app's own origin, under /api (api/client.ts). */
export const directoryAddress = () => `${window.location.origin}/api/v1/scim/v2`;

export function readKeys(): Promise<ProvisioningKeys> {
  return body(api.GET("/v1/provisioning/keys"));
}

export function readPeople(): Promise<People> {
  return body(api.GET("/v1/provisioning/people"));
}

export function listWithAccess(cursor?: string): Promise<Page<PersonWithAccess>> {
  return body(
    api.GET("/v1/provisioning/people/with-access", { params: { query: { limit: 50, cursor } } }),
  );
}

/** Makes a key of the directory and returns its text, this once. */
export function makeDirectoryKey(name: string, days: number): Promise<string> {
  return createKey({ name, permissions: ["scim.provision"], expires_in_days: days });
}

/** What follows when this key is revoked: no other works; the other may not be in use yet; or it is. */
export function afterRevoking(
  key: ProvisioningKey,
  keys: readonly ProvisioningKey[],
): "only" | "needed" | "replaced" {
  const other = keys.find(({ id }) => id !== key.id);
  if (other === undefined) return "only";
  if (other.last_used_at === null) return "needed";
  return key.last_used_at === null || Date.parse(other.last_used_at) > Date.parse(key.last_used_at)
    ? "replaced"
    : "needed";
}

/** When the last key stopped: it was revoked, or its time was over. */
export function endOf(key: ProvisioningKey): string {
  const { revoked_at: revoked, expires_at: expires } = key;
  return revoked !== null && Date.parse(revoked) < Date.parse(expires) ? revoked : expires;
}

/** Why somebody still has access; a reason that this version does not know has general words. */
export function reasonMessage(reason: string): MessageId {
  const id = `admin.directory.reason.${reason}`;
  return id in catalogues[DEFAULT_LOCALE] ? (id as MessageId) : "admin.directory.reason.other";
}
