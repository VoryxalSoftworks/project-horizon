/**
 * The calls to the console's own service, typed by `api/console.openapi.yaml` (`pnpm --filter @horizon/console generate`).
 * It answers under `/console/v1` of the app's own origin. Every call carries the token of the signed-in platform admin.
 */
import createClient from "openapi-fetch";
import type { Session } from "@horizon/web-kit/session";

import type { components, paths } from "./schema";

export type Schemas = components["schemas"];
export type ConsoleApi = ReturnType<typeof consoleApi>;

export function consoleApi(session: Session) {
  return createClient<paths>({
    baseUrl: window.location.origin,
    fetch: (request) => session.fetch(request),
  });
}
