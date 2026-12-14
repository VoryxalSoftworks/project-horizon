/**
 * The web app's calls to the Horizon API, through the client generated from `api/openapi.yaml`.
 *
 * The API is under `/api`, which the dev server proxies (vite.config.ts). The deployed origin and the
 * signed-in caller come with #85.
 */
import { createApiClient } from "@horizon/api-client-ts";

export const api = createApiClient({
  baseUrl: `${window.location.origin}/api`,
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
