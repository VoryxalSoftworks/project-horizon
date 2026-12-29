import type { Me } from "../auth/me";

/** What `GET /v1/me` answers for a synthetic viewer of a synthetic tenant. */
export function meFixture(change: Partial<Me> = {}): Me {
  return {
    user_id: "user-1",
    display_name: "Ana Souza",
    tenant: { id: "9a1b2c3d-0000-4000-8000-000000000001", name: "Acme Foods" },
    roles: ["viewer"],
    permissions: ["data.read"],
    locale: null,
    data_scope: { limits: [] },
    ...change,
  };
}

/** An API for the whole app: `/v1/me` answers `me`, and everything else is empty. */
export function apiFor(me: Me): (request: Request) => Response {
  return (request) => {
    const { pathname } = new URL(request.url);
    if (pathname === "/api/v1/me") return Response.json(me);
    if (pathname === "/api/v1/feature-flags") return Response.json({ flags: [] });
    if (pathname === "/api/v1/notifications/unread-count") return Response.json({ unread: 0 });
    if (pathname === "/api/version") return Response.json({ version: "1.2.3" });
    return Response.json({ items: [], next_cursor: null });
  };
}
