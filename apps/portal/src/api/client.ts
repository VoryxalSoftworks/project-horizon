/**
 * The calls to the portal's own service, typed by `api/portal.openapi.yaml` (`pnpm --filter @horizon/portal generate`).
 * It answers under `/portal/v1` of the app's own origin. Every call carries the token of the signed-in person.
 */
import createClient from "openapi-fetch";
import type { Session } from "@horizon/web-kit/session";

import type { components, paths } from "./schema";

export type Schemas = components["schemas"];
export type PortalApi = ReturnType<typeof portalApi>;

export function portalApi(session: Session) {
  return createClient<paths>({
    baseUrl: window.location.origin,
    fetch: (request) => session.fetch(request),
  });
}
