/**
 * Where the environment's Keycloak is. The web image is built once and promoted by digest, so this can't be built
 * in: a deployed app reads `/config.json`, which the `web` chart renders (`web.signIn.issuer`). The dev server uses
 * the local stack's Keycloak: its customers' realm, unless the app names another.
 */
import { SignInError } from "./errors";

export interface SignInConfig {
  /** The realm's issuer, as access tokens name it. */
  issuer: string;
}

export const LOCAL_ISSUER = "http://127.0.0.1:8080/realms/horizon";

export async function loadConfig(
  devServer = import.meta.env.DEV,
  localIssuer = LOCAL_ISSUER,
): Promise<SignInConfig> {
  if (devServer) return { issuer: localIssuer };
  let response: Response;
  try {
    response = await fetch("/config.json", { cache: "no-store" });
  } catch {
    throw new SignInError("unreachable");
  }
  if (response.status >= 500) throw new SignInError("unreachable");
  // Some servers answer a missing file with the app's page, which is not JSON.
  const body = (await response.json().catch(() => undefined)) as { issuer?: unknown } | undefined;
  if (!response.ok || typeof body?.issuer !== "string" || body.issuer === "")
    throw new SignInError("not_configured");
  return { issuer: body.issuer };
}
