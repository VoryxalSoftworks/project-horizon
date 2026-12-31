/** The calls of the API keys screen. Each returns the body or throws an `ApiError`. */
import type { components } from "@horizon/api-client-ts";
import { ApiError, body, type Page } from "@horizon/web-kit/lib";

import { api } from "../../api/client";
import type { Permission } from "../../auth/me";
import type { MessageId } from "../../i18n/locales";
import { errorMessage } from "./messages";

export type ApiKey = components["schemas"]["ApiKeyOut"];
export type NewApiKey = components["schemas"]["ApiKeyIn"];
export type KeyPermission = NewApiKey["permissions"][number];
export type KeyState = "active" | "expired" | "revoked";

/** What this screen lets a key hold. The key of a company's directory (SCIM) is made on the
 * company sign-in screen (sso/ProvisioningCard.tsx). */
export const KEY_PERMISSIONS: readonly KeyPermission[] = [
  "data.read",
  "data.ingest",
  "forecast_runs.start",
];
export const MAX_NAME = 128;
export const MAX_DAYS = 365;

/** The tenant's keys, the newest first, without their text. */
export function listKeys(limit: number, cursor?: string): Promise<Page<ApiKey>> {
  return body(api.GET("/v1/api-keys", { params: { query: { limit, cursor } } }));
}

/** Makes a key and returns its text, which the API shows in this answer only. Sent again, it makes another key. */
export async function createKey(key: NewApiKey): Promise<string> {
  return (await body(api.POST("/v1/api-keys", { body: key }))).key;
}

/** Safe to repeat. */
export async function revokeKey(keyId: string): Promise<void> {
  // The answer to a success has no body, which `body` takes for a failure.
  const call = api.DELETE("/v1/api-keys/{key_id}", { params: { path: { key_id: keyId } } });
  await body(call.then(({ response, error }) => ({ data: response.ok || undefined, error })));
}

/** Whether a failed `createKey` may have made a key all the same: no answer came, or one that
 * does not say what happened. */
export function mayBeMade(error: unknown): boolean {
  return (
    !(error instanceof ApiError) ||
    ["unreachable", "unexpected", "internal_error"].includes(error.code)
  );
}

/** A key's state at `now`. */
export function keyState(key: ApiKey, now: number): KeyState {
  if (key.revoked_at !== null) return "revoked";
  return new Date(key.expires_at).getTime() <= now ? "expired" : "active";
}

export function isKeyPermission(name: Permission): name is KeyPermission {
  return name === "scim.provision" || (KEY_PERMISSIONS as readonly string[]).includes(name);
}

/** The message for a problem code of these calls. */
export function keyError(code: string): MessageId {
  switch (code) {
    case "invalid_api_key":
    case "validation_failed":
      return "admin.apiKeys.refused";
    case "api_key_limit_reached":
      return "admin.apiKeys.limit";
    case "api_key_not_found":
      return "admin.apiKeys.notFound";
    case "may_be_made":
      return "admin.apiKeys.mayBeMade";
    default:
      return errorMessage(code);
  }
}
