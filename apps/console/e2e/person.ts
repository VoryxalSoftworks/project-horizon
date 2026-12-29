/** A synthetic platform admin, made and deleted with the local Keycloak's bootstrap administrator. */
import { randomBytes } from "node:crypto";

import { ISSUER } from "./environment.ts";

const { origin, pathname, hostname } = new URL(ISSUER);
if (!["localhost", "127.0.0.1"].includes(hostname))
  throw new Error("this test makes accounts, so it runs against a Keycloak on this computer only");
const REALM = `${origin}/admin${pathname}`;

export interface Person {
  email: string;
  password: string;
  remove: () => Promise<void>;
}

async function administrator(): Promise<(path: string, init?: RequestInit) => Promise<Response>> {
  const answer = await fetch(`${origin}/realms/master/protocol/openid-connect/token`, {
    method: "POST",
    body: new URLSearchParams({
      client_id: "admin-cli",
      grant_type: "password",
      username: process.env.HORIZON_KC_ADMIN ?? "admin",
      password: process.env.HORIZON_KC_ADMIN_PASSWORD ?? "admin",
    }),
  });
  if (!answer.ok) throw new Error(`Keycloak gave no administrator: ${String(answer.status)}`);
  const { access_token: token } = (await answer.json()) as { access_token: string };
  return async (path, init) => {
    const headers = { Authorization: `Bearer ${token}`, "Content-Type": "application/json" };
    const done = await fetch(path.startsWith("http") ? path : REALM + path, { ...init, headers });
    if (!done.ok) throw new Error(`${init?.method ?? "GET"} ${path}: ${String(done.status)}`);
    return done;
  };
}

/** An account with the role `platform-admin`, a password and no security key yet. */
export async function platformAdmin(): Promise<Person> {
  const admin = await administrator();
  const email = `p-${randomBytes(6).toString("hex")}@example.test`;
  const password = randomBytes(18).toString("base64url");
  const made = await admin("/users", {
    method: "POST",
    body: JSON.stringify({
      email,
      firstName: "Synthetic",
      lastName: "Admin",
      enabled: true,
      emailVerified: true,
      credentials: [{ type: "password", value: password, temporary: false }],
    }),
  });
  const user = made.headers.get("location") ?? "";
  const [client] = (await (await admin("/clients?clientId=horizon-console")).json()) as {
    id: string;
  }[];
  const id = client?.id ?? "";
  const role: unknown = await (await admin(`/clients/${id}/roles/platform-admin`)).json();
  await admin(`${user}/role-mappings/clients/${id}`, {
    method: "POST",
    body: JSON.stringify([role]),
  });
  return {
    email,
    password,
    remove: async () => {
      // The administrator's token lasts a minute, less than this test may.
      await (
        await administrator()
      )(user, { method: "DELETE" });
    },
  };
}
