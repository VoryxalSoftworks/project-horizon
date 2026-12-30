/**
 * The web app's calls to the Horizon API, through the client generated from `api/openapi.yaml`.
 *
 * The API is under `/api` of the app's own origin: the dev server proxies it (vite.config.ts), and a deployed
 * environment's gateway routes it. Every call carries the signed-in caller's token (auth/session.ts).
 */
import { createApiClient } from "@horizon/api-client-ts";
import type { Session } from "@horizon/web-kit/session";

import { session } from "../auth/session";
import type { Locale } from "../i18n/locales";

/** Who the calls are signed by. */
let caller: Pick<Session, "fetch"> = session;

/** Signs every call with another session than the app's: the pane in Excel has one of its own (excel/signIn.ts). */
export function callAs(other: Pick<Session, "fetch">): void {
  caller = other;
}

const API_BASE = `${window.location.origin}/api`;

export const api = createApiClient({
  baseUrl: API_BASE,
  fetch: (request) => caller.fetch(request),
});

/** The API's version, or undefined when it can't be read. */
export async function getVersion(): Promise<string | undefined> {
  try {
    const { data } = await api.GET("/version");
    return data?.version;
  } catch {
    return undefined;
  }
}

/** The tenant's feature flags by key; none when they can't be read, so every flag stays off. */
export async function getFeatureFlags(): Promise<ReadonlyMap<string, boolean>> {
  try {
    const { data } = await api.GET("/v1/feature-flags");
    return new Map((data?.flags ?? []).map((flag) => [flag.key, flag.enabled]));
  } catch {
    return new Map();
  }
}

/** Saves the language on the user's profile. When it can't, the choice holds in this page and the profile keeps the old one. */
export async function saveLocale(locale: Locale): Promise<void> {
  try {
    await api.PUT("/v1/me/locale", { body: { locale } });
  } catch {
    // Nothing to undo: the next page load applies the profile's language.
  }
}
