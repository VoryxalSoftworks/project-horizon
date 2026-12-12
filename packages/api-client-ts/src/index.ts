/** The typed client of the Horizon API. Types come from `api/openapi.yaml` (see README). */
import createClient, { type Client, type ClientOptions } from "openapi-fetch";

import type { paths } from "./schema";

export type { components, paths } from "./schema";

export type ApiClient = Client<paths>;

/** A client of the API at `options.baseUrl`; every call is typed by its path and method. */
export function createApiClient(options: ClientOptions): ApiClient {
  return createClient<paths>(options);
}
