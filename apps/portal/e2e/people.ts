/** Synthetic people of suppliers in the local Keycloak, and the customer that invites them (portal_tenant.py). */
import { execFileSync } from "node:child_process";
import { randomBytes } from "node:crypto";
import { fileURLToPath } from "node:url";

import { ISSUER } from "./environment.ts";

const { origin, pathname, hostname } = new URL(ISSUER);
if (!["localhost", "127.0.0.1"].includes(hostname))
  throw new Error("this test makes accounts, so it runs against a Keycloak on this computer only");
const USERS = `${origin}/admin${pathname}/users`;

export interface Person {
  email: string;
  password: string;
  /** What the customer sent to this person's supplier, and to no other. */
  sent: { supplier: string; forecast: string; item: string };
}

export interface World {
  customer: string;
  /** In each forecast. */
  lines: number;
  people: Person[];
  remove: () => Promise<void>;
}

/** What portal_tenant.py says of the tenant that it made. */
interface Made {
  tenant: string;
  customer: string;
  lines: number;
  suppliers: (Person["sent"] & { person: string })[];
}

async function administrator(): Promise<(url: string, init?: RequestInit) => Promise<Response>> {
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
  return async (url, init) => {
    const headers = { Authorization: `Bearer ${token}`, "Content-Type": "application/json" };
    const done = await fetch(url, { ...init, headers });
    if (!done.ok) throw new Error(`${init?.method ?? "GET"} ${url}: ${String(done.status)}`);
    return done;
  };
}

function tenant(...args: string[]): string {
  const script = "tests/migrations/portal_tenant.py";
  const cwd = fileURLToPath(new URL("../../../backend", import.meta.url));
  return execFileSync("uv", ["run", "--no-sync", "python", script, ...args], {
    cwd,
    encoding: "utf8",
  });
}

/** As many people as asked, each with a password and no second factor yet, each of a supplier of its own. */
export async function invite(count: number): Promise<World> {
  const admin = await administrator();
  const accounts: { email: string; password: string; url: string; id: string }[] = [];
  const removeAccounts = async () => {
    const again = await administrator(); // the first token lasts a minute
    for (const { url } of accounts) await again(url, { method: "DELETE" });
  };
  let made: Made;
  try {
    while (accounts.length < count) {
      const email = `s-${randomBytes(6).toString("hex")}@supplier.example`;
      const password = randomBytes(18).toString("base64url");
      const answer = await admin(USERS, {
        method: "POST",
        body: JSON.stringify({
          username: email,
          email,
          enabled: true,
          emailVerified: true,
          credentials: [{ type: "password", value: password, temporary: false }],
        }),
      });
      const url = answer.headers.get("location") ?? "";
      accounts.push({ email, password, url, id: url.split("/").pop() ?? "" });
    }
    made = JSON.parse(tenant("make", ...accounts.map(({ id }) => id))) as Made;
  } catch (error) {
    await removeAccounts();
    throw error;
  }
  return {
    customer: made.customer,
    lines: made.lines,
    people: accounts.map(({ email, password, id }) => {
      const sent = made.suppliers.find(({ person }) => person === id);
      if (sent === undefined) throw new Error("a person without a supplier");
      return { email, password, sent };
    }),
    remove: async () => {
      try {
        tenant("remove", made.tenant);
      } finally {
        await removeAccounts();
      }
    },
  };
}
