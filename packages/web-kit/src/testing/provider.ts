/**
 * An identity provider for tests: it answers `fetch` like Keycloak's discovery document and token endpoint, and
 * records what it was asked. Every token is synthetic; their signatures are the word "signature".
 */
import { vi } from "vitest";

export const ISSUER = "http://127.0.0.1:8080/realms/horizon";
export const AUTHORIZE = `${ISSUER}/protocol/openid-connect/auth`;
export const TOKEN = `${ISSUER}/protocol/openid-connect/token`;
export const LOGOUT = `${ISSUER}/protocol/openid-connect/logout`;

function base64url(value: unknown): string {
  const bytes = new TextEncoder().encode(JSON.stringify(value));
  return btoa(String.fromCharCode(...bytes))
    .replaceAll("+", "-")
    .replaceAll("/", "_")
    .replaceAll("=", "");
}

function jwt(claims: Record<string, unknown>): string {
  const header = { alg: "RS256", typ: "JWT", kid: "test" };
  return [base64url(header), base64url(claims), "signature"].join(".");
}

/** The organizations named by the access token a request carries; none without a token. */
export function organizationsIn(request: Request): string[] {
  const payload = request.headers.get("authorization")?.split(".")[1];
  if (payload === undefined) return [];
  const claims = JSON.parse(atob(payload.replaceAll("-", "+").replaceAll("_", "/"))) as {
    tenant_organizations: Record<string, unknown>;
  };
  return Object.keys(claims.tenant_organizations);
}

export interface FakeProvider {
  /** The API's answer to a request, which carries the access token it was sent with. */
  api: (request: Request) => Response | Promise<Response>;
  /** Replaces the token endpoint's next answers, oldest first. */
  tokenAnswers: (() => Response | Promise<Response>)[];
  /** The organizations the user belongs to. */
  organizations: string[];
  /** The one the user picks on Keycloak's selection page, shown for the scope `organization` to a user of several. */
  choice: string | undefined;
  /** Keycloak's session ended: the next sign-in asks for the password, and then offers no choice. */
  asksPassword: boolean;
  /** An organization no token names on its own, though the user belongs to it. */
  unnamed: string | undefined;
  /** The alias of the identity provider that the user comes through; undefined for a Horizon password. */
  identityProvider: string | undefined;
  /** The nonce of the sign-in in progress; `follow` sets it. */
  nonce: string | undefined;
  /** Forms sent to the token endpoint. */
  tokenRequests: URLSearchParams[];
  /** Requests that reached the API. */
  apiRequests: Request[];
  /** Every token issued so far: access, refresh and ID token of each answer. */
  issued: string[];
  /** What Keycloak does with an authorization request: signs the user in and names the callback to open. */
  follow: (authorizationUrl: string) => URL;
}

/** Stubs `fetch` with the provider, and with the API for every other address. `client` is whom its ID tokens are for. */
export function fakeProvider(client = "horizon-web"): FakeProvider {
  let serial = 0;
  let named: string[] = []; // what the tokens of this sign-in name; a refresh keeps it

  /** The organizations a token names for the `organization` scope asked for, as the realm's mapper does. */
  function namedBy(scope: string): string[] {
    const asked = /(?:^| )organization(?::(\S+))?(?: |$)/.exec(scope);
    if (asked === null) return [];
    if (asked[1] === "*") return provider.organizations;
    const one =
      asked[1] ??
      (provider.organizations.length === 1
        ? provider.organizations[0]
        : provider.asksPassword
          ? undefined
          : provider.choice);
    return provider.organizations.filter((alias) => alias === one && alias !== provider.unnamed);
  }

  const provider: FakeProvider = {
    api: () => Response.json({}),
    tokenAnswers: [],
    organizations: ["acme"],
    choice: undefined,
    asksPassword: false,
    unnamed: undefined,
    identityProvider: undefined,
    nonce: undefined,
    tokenRequests: [],
    apiRequests: [],
    issued: [],
    follow(authorizationUrl) {
      const { searchParams } = new URL(authorizationUrl);
      provider.nonce = searchParams.get("nonce") ?? undefined;
      named = namedBy(searchParams.get("scope") ?? "");
      provider.asksPassword = false;
      const callback = new URL(searchParams.get("redirect_uri") ?? "");
      callback.searchParams.set("state", searchParams.get("state") ?? "");
      callback.searchParams.set("iss", ISSUER);
      callback.searchParams.set("code", "the-code");
      return callback;
    },
  };

  function tokens(): Response {
    serial += 1;
    const now = Math.floor(Date.now() / 1000);
    const access = jwt({
      n: serial,
      idp: provider.identityProvider,
      tenant_organizations: Object.fromEntries(named.map((alias) => [alias, { tenant_id: ["t"] }])),
    });
    const refresh = `refresh-${String(serial)}`;
    const id = jwt({
      iss: ISSUER,
      aud: client,
      sub: "user-1",
      iat: now,
      exp: now + 270,
      nonce: provider.nonce,
    });
    provider.issued.push(access, refresh, id);
    return Response.json({
      access_token: access,
      refresh_token: refresh,
      id_token: id,
      token_type: "Bearer",
      expires_in: 270,
    });
  }

  vi.stubGlobal("fetch", async (input: Request | string | URL, init?: RequestInit) => {
    const request = new Request(input, init);
    if (!request.url.startsWith(ISSUER)) {
      provider.apiRequests.push(request);
      return provider.api(request);
    }
    if (request.url === `${ISSUER}/.well-known/openid-configuration`)
      return Response.json({
        issuer: ISSUER,
        authorization_endpoint: AUTHORIZE,
        token_endpoint: TOKEN,
        end_session_endpoint: LOGOUT,
        authorization_response_iss_parameter_supported: true,
      });
    if (request.url === TOKEN) {
      provider.tokenRequests.push(new URLSearchParams(await request.text()));
      return (provider.tokenAnswers.shift() ?? tokens)();
    }
    return new Response(null, { status: 404 });
  });
  return provider;
}
