import { loadConfig, Session, type SessionOptions } from "@horizon/web-kit/session";

/**
 * The realm of the platform admins on the local stack (ADR-0031). By name, unlike the customers' realm: a browser takes
 * no security key from a page whose host is an IP address. tools/keycloak_local.py gives the realm this address.
 */
export const LOCAL_ISSUER = "http://localhost:8080/realms/horizon-platform";

/** A session of the console: its own client, in a realm without organizations. */
export function consoleSession(options: Omit<SessionOptions, "client"> = {}): Session {
  return new Session({
    client: { id: "horizon-console-web", organizations: false },
    config: () => loadConfig(import.meta.env.DEV, LOCAL_ISSUER),
    ...options,
  });
}

/** The app's session, one per tab. */
export const session = consoleSession();
