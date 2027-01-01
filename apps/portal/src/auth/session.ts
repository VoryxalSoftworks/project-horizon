import { loadConfig, Session, type SessionOptions } from "@horizon/web-kit/session";

/** The realm of the suppliers' people on the local stack (ADR-0036). */
export const LOCAL_ISSUER = "http://127.0.0.1:8080/realms/horizon-suppliers";

/** A session of the portal: its own client, in a realm without organizations. */
export function portalSession(options: Omit<SessionOptions, "client"> = {}): Session {
  return new Session({
    client: { id: "horizon-portal-web", organizations: false },
    config: () => loadConfig(import.meta.env.DEV, LOCAL_ISSUER),
    ...options,
  });
}

/** The app's session, one per tab. */
export const session = portalSession();
