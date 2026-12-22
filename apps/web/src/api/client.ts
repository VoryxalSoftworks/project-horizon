/**
 * The web app's calls to the Horizon API, through the client generated from `api/openapi.yaml`.
 *
 * The API is under `/api`, which the dev server proxies (vite.config.ts). The deployed origin and the
 * signed-in caller come with #85.
 */
import { createApiClient } from "@horizon/api-client-ts";

/** Where the API is; also the base of links the browser opens itself, such as a download. */
export const API_BASE = `${window.location.origin}/api`;

export const api = createApiClient({
  baseUrl: API_BASE,
  fetch: (request) => globalThis.fetch(request), // looked up per call, so tests can stub it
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
