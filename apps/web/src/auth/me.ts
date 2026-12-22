/** Who is signed in and what they may do, from `GET /v1/me` (08-multi-tenancy-and-security §3). */
import { createApiClient, type components } from "@horizon/api-client-ts";

import { SignInError } from "./errors";
import type { Session } from "./session";

export type Me = components["schemas"]["MeOut"];
export type Permission = components["schemas"]["Permission"];

export type MeAnswer =
  | { kind: "me"; me: Me }
  /** The API does not take the token, or there is none: it names no organization, or several. */
  | { kind: "unauthenticated" }
  /** The token's organization has no tenant. */
  | { kind: "no_tenant" }
  | { kind: "unreachable" };

export async function readMe(session: Session): Promise<MeAnswer> {
  const client = createApiClient({
    baseUrl: `${window.location.origin}/api`,
    fetch: (request) => session.fetchOnce(request),
  });
  try {
    const { data, response } = await client.GET("/v1/me");
    if (data !== undefined) return { kind: "me", me: data };
    if (response.status === 401) return { kind: "unauthenticated" };
    if (response.status === 404) return { kind: "no_tenant" };
  } catch (error) {
    if (error instanceof SignInError) throw error; // the session's own reason, such as `expired`
    // Otherwise no answer, or one that is not the API's.
  }
  return { kind: "unreachable" };
}
