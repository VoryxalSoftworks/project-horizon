/**
 * The signed-in session: OIDC Authorization Code + PKCE against Keycloak (08-multi-tenancy-and-security §2).
 *
 * - Tokens live in this object only, never in localStorage, sessionStorage, a cookie or a URL. A reload loses them
 *   and goes through Keycloak again, whose session cookie answers without a password.
 * - sessionStorage holds the sign-in in progress (state, nonce, PKCE verifier and the page to return to), deleted
 *   when its callback arrives, and the aliases of the organization last used and of the identity provider the user
 *   came through, which are not credentials.
 * - A refresh token works once, so every caller shares one refresh. It runs when a call needs it, never on a timer:
 *   an idle user's Keycloak session goes idle too.
 * - A page load asks Keycloak for all of the user's organizations. One: that token is the session's. Several: the
 *   API refuses such a token, so it is dropped and one organization is asked for, inside the Keycloak session.
 */
import * as oauth from "oauth4webapi";

import { loadConfig, type SignInConfig } from "./config";
import { SignInError } from "./errors";

export { SignInError, type SignInFailure } from "./errors";

/** The client of the realm that an app signs in as. */
export interface SignInClient {
  id: string;
  /**
   * Whether its users belong to organizations, one of which a session is for, as the customers' realm has them. Without,
   * the sign-in asks for no more than `openid`.
   */
  organizations: boolean;
}

const CUSTOMERS: SignInClient = { id: "horizon-web", organizations: true };

export const CALLBACK_PATH = "/callback";
export const SIGNED_OUT_PATH = "/signed-out";
/**
 * Where the people of an organization with its own identity provider sign in: `/sso/<alias>` (ADR-0032). `/sso` alone
 * is the way to the password form for somebody whose provider does not work.
 */
const PROVIDER_PATH = /^\/sso(?:\/([a-z][a-z0-9-]{2,39}))?\/?$/;

const PENDING_KEY = "horizon.signIn";
const ORGANIZATION_KEY = "horizon.organization";
const PROVIDER_KEY = "horizon.identityProvider";
const CHANNEL = "horizon.session";

/** A token this close to its end is refreshed before it is used. */
const REFRESH_BEFORE_MS = 30_000;

interface Tokens {
  access: string;
  expiresAt: number;
  refresh: string | undefined;
  id: string | undefined;
}

/**
 * What a sign-in asks Keycloak for: `every` organization of the user, the one this tab used last, or, on
 * Keycloak's selection page, the user's choice.
 */
type Ask = "every" | "last-used" | "choose";

/** A sign-in that went to Keycloak and has not come back. */
interface Pending {
  state: string;
  nonce: string;
  verifier: string;
  returnTo: string;
  ask: Ask;
  /** Asked again after a token that named no organization. Kept until the sign-in ends, so it can't go in circles. */
  again: boolean;
}

/** Why a session ended: Keycloak or the API no longer accepts it, or the user signed out. */
export type SessionEnd = "expired" | "signed-out";

export interface SessionOptions {
  /** The customers' app, unless it says otherwise. */
  client?: SignInClient;
  /** The path of the app that Keycloak sends the user back to: a redirect URI of the client. */
  callbackPath?: string;
  config?: () => Promise<SignInConfig>;
  /** Leaves the app for this address. */
  open?: (url: string) => void;
  /** Leaves the app by posting a form. */
  post?: (url: string, fields: Record<string, string>) => void;
}

/** How this path of the app signs in: through an organization's provider, or with a password. Undefined for a page. */
export function signInAt(pathname: string): { provider: string | null } | undefined {
  const found = PROVIDER_PATH.exec(pathname);
  return found === null ? undefined : { provider: found[1] ?? null };
}

/** `replace`, so Back does not lead to a page that only redirects. */
function openPage(url: string): void {
  window.location.replace(url);
}

function postForm(url: string, fields: Record<string, string>): void {
  const form = document.createElement("form");
  form.method = "post";
  form.action = url;
  for (const [name, value] of Object.entries(fields)) {
    const input = document.createElement("input");
    input.type = "hidden";
    input.name = name;
    input.value = value;
    form.append(input);
  }
  document.body.append(form);
  form.submit();
  form.remove(); // it holds the ID token
}

function isLoopback(url: URL): boolean {
  return ["127.0.0.1", "localhost", "[::1]"].includes(url.hostname);
}

/** The library speaks only https, unless told that this issuer is the local stack's (`isLoopback`). */
function http(insecure: boolean) {
  // eslint-disable-next-line @typescript-eslint/no-deprecated -- marked so to stand out; never set for a deployed issuer
  return { [oauth.allowInsecureRequests]: insecure };
}

interface Named {
  organizations: string[];
  /** The alias of the identity provider the user came through; undefined for a Horizon password. */
  provider: string | undefined;
}

/** What an access token names. Only a hint for the next sign-in: the API verifies the token. */
function namedIn(accessToken: string): Named {
  try {
    const payload = (accessToken.split(".")[1] ?? "").replaceAll("-", "+").replaceAll("_", "/");
    const bytes = Uint8Array.from(atob(payload), (char) => char.charCodeAt(0));
    const claims = JSON.parse(new TextDecoder().decode(bytes)) as {
      tenant_organizations?: Record<string, unknown>;
      idp?: string;
    };
    return { organizations: Object.keys(claims.tenant_organizations ?? {}), provider: claims.idp };
  } catch {
    return { organizations: [], provider: undefined };
  }
}

/** What Keycloak refused (an OAuth error, or an answer that fails a check) apart from what it did not answer. */
function failure(error: unknown): SignInError {
  if (error instanceof SignInError) return error;
  const refused =
    error instanceof oauth.AuthorizationResponseError ||
    (error instanceof oauth.ResponseBodyError && error.status < 500 && error.status !== 429) ||
    error instanceof oauth.WWWAuthenticateChallengeError ||
    (error instanceof oauth.OperationProcessingError && !isBadGateway(error));
  return new SignInError(refused ? "refused" : "unreachable", { cause: error });
}

/** Something other than Keycloak answered, such as a proxy's error page. */
function isBadGateway(error: oauth.OperationProcessingError): boolean {
  return (
    error.code === oauth.RESPONSE_IS_NOT_CONFORM ||
    error.code === oauth.RESPONSE_IS_NOT_JSON ||
    error.code === oauth.PARSE_ERROR
  );
}

function withToken(request: Request, token: string): Request {
  const headers = new Headers(request.headers);
  headers.set("Authorization", `Bearer ${token}`);
  return new Request(request, { headers });
}

export class Session {
  #tokens: Tokens | undefined;
  #several = false;
  #refreshing: Promise<string> | undefined;
  #provider: { server: oauth.AuthorizationServer; insecure: boolean } | undefined;
  readonly #listeners = new Set<(end: SessionEnd) => void>();
  readonly #channel = new BroadcastChannel(CHANNEL);
  readonly #client: oauth.Client;
  readonly #organizations: boolean;
  readonly #callback: string;
  readonly #config: () => Promise<SignInConfig>;
  readonly #open: (url: string) => void;
  readonly #post: (url: string, fields: Record<string, string>) => void;

  constructor({
    client = CUSTOMERS,
    callbackPath = CALLBACK_PATH,
    config = loadConfig,
    open = openPage,
    post = postForm,
  }: SessionOptions = {}) {
    this.#client = { client_id: client.id };
    this.#organizations = client.organizations;
    this.#callback = window.location.origin + callbackPath;
    this.#config = config;
    this.#open = open;
    this.#post = post;
    this.#channel.onmessage = () => {
      this.#end("signed-out"); // another tab signed out
    };
  }

  get signedIn(): boolean {
    return this.#tokens !== undefined;
  }

  /** Whether the user belonged to more than one organization when this page loaded. */
  get severalOrganizations(): boolean {
    return this.#several;
  }

  /** Calls `listener` when a session that was open ends; returns how to stop. */
  onEnd(listener: (end: SessionEnd) => void): () => void {
    this.#listeners.add(listener);
    return () => {
      this.#listeners.delete(listener);
    };
  }

  close(): void {
    this.#channel.close();
  }

  /**
   * Leaves for Keycloak's sign-in; the user comes back to `returnTo`, a path of this app. `provider` is the alias of
   * the organization whose identity provider signs them in, or null for the password form. Without it, the one that
   * they last came through in this tab: they have no password.
   */
  async signIn({
    returnTo,
    provider,
  }: {
    returnTo: string;
    provider?: string | null;
  }): Promise<void> {
    if (provider === null) sessionStorage.removeItem(PROVIDER_KEY);
    await this.#leave(returnTo, "every", false, provider ?? sessionStorage.getItem(PROVIDER_KEY));
  }

  /**
   * Forgets the tokens, then leaves for Keycloak's selection page, which asks for no password within its session.
   * The organization in use stays the one used last until another is chosen.
   */
  async switchOrganization(returnTo: string): Promise<void> {
    this.#tokens = undefined;
    await this.#leave(returnTo, "choose");
  }

  async #leave(
    returnTo: string,
    ask: Ask,
    again = false,
    provider: string | null = null,
  ): Promise<void> {
    try {
      const { server } = await this.#discover();
      const pending: Pending = {
        state: oauth.generateRandomState(),
        nonce: oauth.generateRandomNonce(),
        verifier: oauth.generateRandomCodeVerifier(),
        returnTo,
        ask,
        again,
      };
      const lastUsed = ask === "last-used" ? sessionStorage.getItem(ORGANIZATION_KEY) : null;
      const organization = ask === "every" ? "*" : lastUsed;
      // `profile` puts the user's name in the token, for GET /v1/me.
      const scope = this.#organizations
        ? `openid profile organization${organization === null ? "" : `:${organization}`}`
        : "openid";
      const url = new URL(server.authorization_endpoint ?? "");
      url.search = new URLSearchParams({
        client_id: this.#client.client_id,
        response_type: "code",
        redirect_uri: this.#callback,
        scope,
        state: pending.state,
        nonce: pending.nonce,
        code_challenge: await oauth.calculatePKCECodeChallenge(pending.verifier),
        code_challenge_method: "S256",
        // Keycloak goes straight to that provider. One it does not have leads to its password form.
        ...(provider !== null ? { kc_idp_hint: provider } : {}),
      }).toString();
      sessionStorage.setItem(PENDING_KEY, JSON.stringify(pending));
      this.#open(url.href);
    } catch (error) {
      throw failure(error);
    }
  }

  /**
   * Finishes the sign-in whose callback opened as `url`. A sign-in can be finished once. `leaving`: the token
   * did not name one organization of several, and the app is on its way to Keycloak again.
   */
  async complete(url: URL): Promise<{ returnTo: string; leaving: boolean }> {
    const stored = sessionStorage.getItem(PENDING_KEY);
    sessionStorage.removeItem(PENDING_KEY);
    if (stored === null) throw new SignInError("refused");
    const pending = JSON.parse(stored) as Pending;
    try {
      const { server, insecure } = await this.#discover();
      const parameters = oauth.validateAuthResponse(server, this.#client, url, pending.state);
      const response = await oauth.authorizationCodeGrantRequest(
        server,
        this.#client,
        oauth.None(),
        parameters,
        this.#callback,
        pending.verifier,
        http(insecure),
      );
      const answer = await oauth.processAuthorizationCodeResponse(server, this.#client, response, {
        expectedNonce: pending.nonce,
        requireIdToken: true,
      });
      const { organizations } = namedIn(answer.access_token);
      if (pending.ask === "every" && organizations.length > 1) {
        const lastUsed = sessionStorage.getItem(ORGANIZATION_KEY);
        const known = lastUsed !== null && organizations.includes(lastUsed);
        const ask = known && !pending.again ? "last-used" : "choose";
        await this.#leave(pending.returnTo, ask, pending.again);
        return { returnTo: pending.returnTo, leaving: true };
      }
      if (pending.ask !== "every" && organizations.length === 0 && !pending.again) {
        // Keycloak's session had ended: a sign-in that asks for the password offers no choice, the next one does.
        // Or the user left the organization meanwhile, and which ones they have is asked anew.
        await this.#leave(pending.returnTo, pending.ask === "choose" ? "choose" : "every", true);
        return { returnTo: pending.returnTo, leaving: true };
      }
      this.#several = pending.ask !== "every";
      this.#keep(answer);
    } catch (error) {
      const failed = failure(error);
      // The organization of the last sign-in may be the reason: it can be renamed, or not be this user's.
      if (failed.reason === "refused") {
        sessionStorage.removeItem(ORGANIZATION_KEY);
        sessionStorage.removeItem(PROVIDER_KEY); // so that trying again shows the password form
      }
      throw new SignInError(failed.reason, { cause: error }, pending.returnTo);
    }
    return { returnTo: pending.returnTo, leaving: false };
  }

  /**
   * `fetch` as the signed-in caller. A call refused with 401 is repeated once with a new token; when that is
   * refused too, the session is over. With nobody signed in, the request goes as it is (the development identity).
   */
  async fetch(request: Request): Promise<Response> {
    if (this.#tokens === undefined) return globalThis.fetch(request);
    const token = await this.#accessToken();
    const again = request.clone();
    const response = await globalThis.fetch(withToken(request, token));
    if (response.status !== 401) return response;
    const fresh = await this.#refresh(token);
    const second = await globalThis.fetch(withToken(again, fresh));
    if (second.status === 401) this.#end("expired");
    return second;
  }

  /** `fetch` with the token as it is: the first call after a sign-in, whose 401 says the token names no tenant. */
  async fetchOnce(request: Request): Promise<Response> {
    if (this.#tokens === undefined) return globalThis.fetch(request);
    return globalThis.fetch(withToken(request, await this.#accessToken()));
  }

  /** The token itself, for what is no `fetch`, such as a socket; undefined with nobody signed in. It is refreshed as for
   * a call, so asking for it keeps the session open: only for a person who is there. */
  async token(): Promise<string | undefined> {
    return this.#tokens === undefined ? undefined : this.#accessToken();
  }

  /** Gets a newer token now, for roles given since this one was issued. Nobody signed in has none to renew. */
  async renew(): Promise<void> {
    if (this.#tokens !== undefined) await this.#refresh(this.#tokens.access);
  }

  /** Forgets the tokens here and in the app's other tabs, then ends the Keycloak session in its logout page. */
  async signOut(): Promise<void> {
    const id = this.#tokens?.id;
    this.#channel.postMessage("signed-out");
    this.#end("signed-out");
    const { server } = await this.#discover().catch((error: unknown) => {
      throw failure(error);
    });
    if (server.end_session_endpoint === undefined) throw new SignInError("not_configured");
    // Posted: the ID token must not end up in the browser's history or a server's log.
    this.#post(server.end_session_endpoint, {
      client_id: this.#client.client_id,
      ...(id === undefined ? {} : { id_token_hint: id }),
      post_logout_redirect_uri: window.location.origin + SIGNED_OUT_PATH,
    });
  }

  async #accessToken(): Promise<string> {
    const tokens = this.#tokens;
    if (tokens === undefined) throw new SignInError("expired");
    if (Date.now() < tokens.expiresAt - REFRESH_BEFORE_MS) return tokens.access;
    try {
      return await this.#refresh(tokens.access);
    } catch (error) {
      // Keycloak did not answer, but this token still works for a moment.
      if (this.#tokens === tokens && Date.now() < tokens.expiresAt) return tokens.access;
      throw error;
    }
  }

  /** A token newer than `stale`. */
  async #refresh(stale: string): Promise<string> {
    if (this.#tokens !== undefined && this.#tokens.access !== stale) return this.#tokens.access;
    this.#refreshing ??= this.#requestRefresh().finally(() => {
      this.#refreshing = undefined;
    });
    return this.#refreshing;
  }

  async #requestRefresh(): Promise<string> {
    const before = this.#tokens;
    if (before?.refresh === undefined) {
      this.#end("expired");
      throw new SignInError("expired");
    }
    let answer: oauth.TokenEndpointResponse;
    try {
      const { server, insecure } = await this.#discover();
      const response = await oauth.refreshTokenGrantRequest(
        server,
        this.#client,
        oauth.None(),
        before.refresh,
        http(insecure),
      );
      answer = await oauth.processRefreshTokenResponse(server, this.#client, response);
    } catch (error) {
      const failed = failure(error);
      if (failed.reason !== "refused") throw failed;
      if (this.#tokens === before) this.#end("expired");
      throw new SignInError("expired", { cause: error });
    }
    if (this.#tokens !== before) throw new SignInError("expired"); // signed out meanwhile
    return this.#keep(answer).access;
  }

  #keep(answer: oauth.TokenEndpointResponse): Tokens {
    const tokens: Tokens = {
      access: answer.access_token,
      expiresAt: Date.now() + (answer.expires_in ?? 0) * 1000,
      refresh: answer.refresh_token,
      id: answer.id_token ?? this.#tokens?.id,
    };
    this.#tokens = tokens;
    const { organizations, provider } = namedIn(tokens.access);
    if (provider === undefined) sessionStorage.removeItem(PROVIDER_KEY);
    else sessionStorage.setItem(PROVIDER_KEY, provider);
    const [organization, ...others] = organizations;
    if (organization !== undefined && others.length === 0)
      sessionStorage.setItem(ORGANIZATION_KEY, organization);
    return tokens;
  }

  #end(end: SessionEnd): void {
    if (end === "signed-out") {
      sessionStorage.removeItem(ORGANIZATION_KEY);
      sessionStorage.removeItem(PROVIDER_KEY);
    }
    if (this.#tokens === undefined) return;
    this.#tokens = undefined;
    for (const listener of this.#listeners) listener(end);
  }

  async #discover(): Promise<{ server: oauth.AuthorizationServer; insecure: boolean }> {
    if (this.#provider !== undefined) return this.#provider;
    const { issuer } = await this.#config();
    if (!URL.canParse(issuer)) throw new SignInError("not_configured");
    const url = new URL(issuer);
    const insecure = url.protocol === "http:" && isLoopback(url);
    if (url.protocol !== "https:" && !insecure) throw new SignInError("not_configured");
    const response = await oauth.discoveryRequest(url, http(insecure));
    this.#provider = { server: await oauth.processDiscoveryResponse(url, response), insecure };
    return this.#provider;
  }
}
