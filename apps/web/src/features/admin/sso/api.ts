/** The calls of the company sign-in screen. Each throws an `ApiError` when the API refuses it. */
import type { components } from "@horizon/api-client-ts";

import { api } from "../../../api/client";
import { ApiError, body } from "../../../lib/apiError";

export type Sso = components["schemas"]["SsoOut"];
export type Domain = components["schemas"]["SsoDomainOut"];
export type Connection = components["schemas"]["SsoConnectionOut"];
export type ConnectionIn = components["schemas"]["SsoConnectionIn"];
export type Pair = components["schemas"]["SsoGroupRole"];

/** The settings and the version of the connection, which a change of it names. */
export interface Read {
  sso: Sso;
  version: string;
}

export async function readSso(): Promise<Read> {
  const call = api.GET("/v1/sso");
  const sso = await body(call);
  const { response } = await call;
  return { sso, version: response.headers.get("ETag") ?? "" };
}

export async function addDomain(name: string): Promise<void> {
  await body(api.POST("/v1/sso/domains", { body: { name } }));
}

export async function verifyDomain(id: string): Promise<void> {
  await body(
    api.POST("/v1/sso/domains/{domain_id}:verify", { params: { path: { domain_id: id } } }),
  );
}

export function removeDomain(id: string): Promise<void> {
  return taken(api.DELETE("/v1/sso/domains/{domain_id}", { params: { path: { domain_id: id } } }));
}

export function putConnection(version: string, connection: ConnectionIn): Promise<void> {
  return taken(
    api.PUT("/v1/sso/connection", {
      params: { header: { "If-Match": version } },
      body: connection,
    }),
  );
}

/** An answer without a body. */
async function taken(call: Promise<{ error?: unknown; response: Response }>): Promise<void> {
  let answer: { error?: unknown; response: Response };
  try {
    answer = await call;
  } catch {
    throw new ApiError("unreachable");
  }
  if (answer.response.ok) return;
  const problem = answer.error as { code?: unknown } | undefined;
  throw new ApiError(typeof problem?.code === "string" ? problem.code : "unexpected", problem);
}
