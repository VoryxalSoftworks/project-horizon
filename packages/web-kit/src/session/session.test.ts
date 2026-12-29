import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import {
  AUTHORIZE,
  ISSUER,
  LOGOUT,
  fakeProvider,
  organizationsIn,
  type FakeProvider,
} from "../testing/provider";
import { Session, SignInError, signInAt, type SessionEnd } from "./session";

const PAGE = "/forecast-runs?status=published#top";

let provider: FakeProvider;
let opened: string[];
let posted: { url: string; fields: Record<string, string> }[];
let sessions: Session[];

function newSession(issuer = ISSUER): Session {
  const session = new Session({
    config: () => Promise.resolve({ issuer }),
    open: (url) => opened.push(url),
    post: (url, fields) => posted.push({ url, fields }),
  });
  sessions.push(session);
  return session;
}

function lastScope(): string | null {
  return new URL(opened.at(-1) ?? "").searchParams.get("scope");
}

/** Signs in: the redirect to Keycloak, then the callback in the page Keycloak opens. */
async function signedIn(returnTo = PAGE): Promise<Session> {
  await newSession().signIn({ returnTo });
  const session = newSession(); // the redirect unloaded the page: nothing in memory survived
  await session.complete(provider.follow(opened.at(-1) ?? ""));
  return session;
}

function call(session: Session, method = "GET", body?: string): Promise<Response> {
  return session.fetch(
    new Request(`${window.location.origin}/api/v1/thing`, { method, body: body ?? null }),
  );
}

function bearer(index: number): string | null | undefined {
  return provider.apiRequests.at(index)?.headers.get("authorization");
}

function refused(): Response {
  return Response.json({ error: "invalid_grant" }, { status: 400 });
}

function accessTokens(): string[] {
  return provider.issued.filter((_, index) => index % 3 === 0);
}

beforeEach(() => {
  provider = fakeProvider();
  opened = [];
  posted = [];
  sessions = [];
});

afterEach(() => {
  for (const session of sessions) session.close();
  vi.useRealTimers();
  sessionStorage.clear();
  localStorage.clear();
});

describe("sign-in", () => {
  it("signs in with a code and a PKCE verifier", async () => {
    await newSession().signIn({ returnTo: PAGE });

    const url = new URL(opened[0] ?? "");
    expect(url.origin + url.pathname).toBe(AUTHORIZE);
    const asked = Object.fromEntries(url.searchParams);
    expect(asked).toMatchObject({
      client_id: "horizon-web",
      response_type: "code",
      redirect_uri: `${window.location.origin}/callback`,
      scope: "openid profile organization:*",
      code_challenge_method: "S256",
    });
    expect(asked.state).toBeTruthy();
    expect(asked.nonce).toBeTruthy();

    const session = newSession();
    const completed = await session.complete(provider.follow(url.href));

    expect(completed).toEqual({ returnTo: PAGE, leaving: false });
    expect(session.signedIn).toBe(true);
    const form = Object.fromEntries(provider.tokenRequests[0] ?? []);
    expect(form).toMatchObject({
      grant_type: "authorization_code",
      code: "the-code",
      redirect_uri: `${window.location.origin}/callback`,
      client_id: "horizon-web",
    });
    const digest = await crypto.subtle.digest(
      "SHA-256",
      new TextEncoder().encode(form.code_verifier),
    );
    const challenge = btoa(String.fromCharCode(...new Uint8Array(digest)));
    expect(asked.code_challenge).toBe(
      challenge.replaceAll("+", "-").replaceAll("/", "_").replaceAll("=", ""),
    );
  });

  it("refuses a callback with another state, and spends the sign-in", async () => {
    await newSession().signIn({ returnTo: PAGE });
    const good = provider.follow(opened[0] ?? "");
    const forged = new URL(good);
    forged.searchParams.set("state", "forged");

    await expect(newSession().complete(forged)).rejects.toMatchObject({ reason: "refused" });
    await expect(newSession().complete(good)).rejects.toMatchObject({ reason: "refused" });
    expect(provider.tokenRequests).toEqual([]);
  });

  it("refuses a callback that is opened again", async () => {
    await newSession().signIn({ returnTo: PAGE });
    const callback = provider.follow(opened[0] ?? "");
    await newSession().complete(callback);
    await expect(newSession().complete(callback)).rejects.toMatchObject({ reason: "refused" });
    expect(provider.tokenRequests).toHaveLength(1);
  });

  it("refuses an ID token with another nonce", async () => {
    await newSession().signIn({ returnTo: PAGE });
    const callback = provider.follow(opened[0] ?? "");
    provider.nonce = "another";
    const session = newSession();
    await expect(session.complete(callback)).rejects.toMatchObject({ reason: "refused" });
    expect(session.signedIn).toBe(false);
  });

  it("says when Keycloak answers that the user was not signed in", async () => {
    await newSession().signIn({ returnTo: PAGE });
    const callback = provider.follow(opened[0] ?? "");
    callback.searchParams.delete("code");
    callback.searchParams.set("error", "access_denied");
    await expect(newSession().complete(callback)).rejects.toMatchObject({ reason: "refused" });
  });

  it("says when Keycloak can't be reached", async () => {
    vi.stubGlobal("fetch", () => Promise.reject(new TypeError("fetch failed")));
    await expect(newSession().signIn({ returnTo: PAGE })).rejects.toMatchObject({
      reason: "unreachable",
    });
    expect(opened).toEqual([]);
  });

  it("goes through the organization's identity provider, until the user signs out", async () => {
    const hint = () => new URL(opened.at(-1) ?? "").searchParams.get("kc_idp_hint");
    await newSession().signIn({ returnTo: "/", provider: "acme" });
    expect(hint()).toBe("acme");
    provider.identityProvider = "acme";
    await newSession().complete(provider.follow(opened.at(-1) ?? ""));

    await newSession().signIn({ returnTo: PAGE }); // the session ended: they have no password to type
    expect(hint()).toBe("acme");
    const session = newSession();
    await session.complete(provider.follow(opened.at(-1) ?? ""));
    await session.signOut();
    await newSession().signIn({ returnTo: PAGE });
    expect(hint()).toBeNull();
  });

  it("shows the password form after the identity provider refused, or once a password was used", async () => {
    const hint = () => new URL(opened.at(-1) ?? "").searchParams.get("kc_idp_hint");
    await newSession().signIn({ returnTo: "/", provider: "acme" });
    const callback = provider.follow(opened.at(-1) ?? "");
    callback.searchParams.delete("code");
    callback.searchParams.set("error", "access_denied");
    await expect(newSession().complete(callback)).rejects.toMatchObject({ reason: "refused" });
    await newSession().signIn({ returnTo: PAGE });
    expect(hint()).toBeNull();

    await newSession().signIn({ returnTo: "/", provider: "acme" });
    await newSession().complete(provider.follow(opened.at(-1) ?? "")); // Keycloak's form, a password
    await newSession().signIn({ returnTo: PAGE });
    expect(hint()).toBeNull();
  });

  it("remembers a provider only once somebody came through it, and has a way out of it", async () => {
    const hint = () => new URL(opened.at(-1) ?? "").searchParams.get("kc_idp_hint");
    await newSession().signIn({ returnTo: "/", provider: "somebody-else" }); // whose page never answers
    await newSession().signIn({ returnTo: PAGE });
    expect(hint()).toBeNull();

    provider.identityProvider = "acme";
    await newSession().signIn({ returnTo: "/", provider: "acme" });
    await newSession().complete(provider.follow(opened.at(-1) ?? ""));
    await newSession().signIn({ returnTo: "/", provider: null });
    expect(hint()).toBeNull();
    await newSession().signIn({ returnTo: PAGE });
    expect(hint()).toBeNull();
  });

  it("knows the addresses that sign in", () => {
    expect(["/sso/acme", "/sso/acme-foods/", "/sso"].map(signInAt)).toEqual([
      { provider: "acme" },
      { provider: "acme-foods" },
      { provider: null },
    ]);
    for (const path of ["/", "/sso/Acme", "/sso/acme/x", "/sso/a%2Fb", "/x/sso/acme", "/ssoacme"])
      expect(signInAt(path)).toBeUndefined();
  });

  it("does not talk to a plain-http issuer that is not this machine", async () => {
    const session = newSession("http://keycloak.example.com/realms/horizon");
    await expect(session.signIn({ returnTo: PAGE })).rejects.toMatchObject({
      reason: "not_configured",
    });
  });
});

describe("a user of several organizations", () => {
  /** Follows the last redirect in a new page load. */
  async function follow(): Promise<{ session: Session; leaving: boolean }> {
    const session = newSession();
    const { leaving } = await session.complete(provider.follow(opened.at(-1) ?? ""));
    return { session, leaving };
  }

  /** A page load: every organization is asked for, then one of them. */
  async function load(): Promise<Session> {
    await newSession().signIn({ returnTo: PAGE });
    expect((await follow()).leaving).toBe(true);
    return (await follow()).session;
  }

  beforeEach(() => {
    provider.organizations = ["acme", "beta"];
    provider.choice = "beta";
  });

  it("a sign-in that names several organizations is not used, and asks for one of them", async () => {
    await newSession().signIn({ returnTo: PAGE });
    const { session, leaving } = await follow();

    expect(leaving).toBe(true);
    expect(session.signedIn).toBe(false);
    expect(lastScope()).toBe("openid profile organization"); // Keycloak's selection page

    const next = newSession();
    expect(await next.complete(provider.follow(opened.at(-1) ?? ""))).toEqual({
      returnTo: PAGE,
      leaving: false,
    });
    expect(next.signedIn).toBe(true);
    expect(next.severalOrganizations).toBe(true);
    await call(next);
    expect(provider.apiRequests.map(organizationsIn)).toEqual([["beta"]]);
  });

  it("a user of one organization is not one of them", async () => {
    provider.organizations = ["acme"];
    expect((await signedIn()).severalOrganizations).toBe(false);
  });

  it("a reload asks for the organization used last", async () => {
    await load();
    await newSession().signIn({ returnTo: PAGE });
    await follow();
    expect(lastScope()).toBe("openid profile organization:beta");
    expect((await follow()).session.severalOrganizations).toBe(true);
  });

  it("lets the user choose when they left the organization used last", async () => {
    await load();
    provider.organizations = ["acme", "gamma"];
    await newSession().signIn({ returnTo: PAGE });
    await follow();
    expect(lastScope()).toBe("openid profile organization");
  });

  it("switching forgets the tokens, and asks for the choice", async () => {
    const session = await load();
    const leaving = session.switchOrganization("/forecast-runs");
    expect(session.signedIn).toBe(false); // at once, before Keycloak is asked
    await leaving;
    expect(lastScope()).toBe("openid profile organization");

    provider.choice = "acme";
    const { session: next } = await follow();
    await call(next);
    expect(provider.apiRequests.map(organizationsIn)).toEqual([["acme"]]);
    expect(next.severalOrganizations).toBe(true);
  });

  it("asks for the choice again when Keycloak's session had ended, once", async () => {
    const session = await load();
    await session.switchOrganization(PAGE);
    provider.asksPassword = true; // so this token names no organization
    expect(await follow()).toMatchObject({ leaving: true });
    expect(lastScope()).toBe("openid profile organization");

    provider.choice = "acme";
    const { session: next, leaving } = await follow();
    expect(leaving).toBe(false);
    await call(next);
    expect(provider.apiRequests.map(organizationsIn)).toEqual([["acme"]]);
  });

  it("does not ask for the choice for ever", async () => {
    const session = await load();
    await session.switchOrganization(PAGE);
    provider.organizations = [];
    expect((await follow()).leaving).toBe(true);
    expect((await follow()).leaving).toBe(false);
  });

  it("lets the user choose, once, when the organization used last can't be signed in to", async () => {
    await load();
    provider.unnamed = "beta";
    await newSession().signIn({ returnTo: PAGE });
    const asked: (string | null)[] = [];
    let leaving = true;
    while (leaving && asked.length < 10) {
      asked.push(lastScope());
      ({ leaving } = await follow());
    }
    expect(asked).toEqual([
      "openid profile organization:*",
      "openid profile organization:beta",
      "openid profile organization:*",
      "openid profile organization",
    ]);
  });

  it("starts over when the user left the organization meanwhile", async () => {
    await load();
    await newSession().signIn({ returnTo: PAGE });
    await follow();
    provider.organizations = ["acme"];
    expect((await follow()).leaving).toBe(true); // organization:beta named none
    expect(lastScope()).toBe("openid profile organization:*");
    expect((await follow()).session.severalOrganizations).toBe(false);
  });

  it("goes back to the organization in use when the user leaves the choice open", async () => {
    const session = await load();
    await session.switchOrganization("/");
    await newSession().signIn({ returnTo: PAGE }); // Back: the page loads again
    await follow();
    expect(lastScope()).toBe("openid profile organization:beta");
  });

  it("a switch is not undone by a refresh that was on its way", async () => {
    const session = await load();
    let answer: (response: Response) => void = () => undefined;
    provider.tokenAnswers = [() => new Promise<Response>((resolve) => (answer = resolve))];
    vi.useFakeTimers({ now: Date.now() + 300_000, toFake: ["Date"] });
    const pending = expect(call(session)).rejects.toBeInstanceOf(SignInError);
    await vi.waitFor(() => {
      expect(provider.tokenRequests).toHaveLength(3);
    });
    await session.switchOrganization("/");
    answer(Response.json({ access_token: "late", token_type: "Bearer", expires_in: 270 }));
    await pending;
    expect(session.signedIn).toBe(false);
    expect(provider.apiRequests).toEqual([]);
  });
});

describe("tokens", () => {
  it("never stores a token: not in localStorage, sessionStorage, a cookie or a URL", async () => {
    const session = await signedIn();
    vi.useFakeTimers({ now: Date.now() + 260_000, toFake: ["Date"] });
    await call(session);
    expect(provider.issued).toHaveLength(6); // refreshed
    await session.signOut();

    const kept = [
      JSON.stringify(Object.entries(localStorage)),
      JSON.stringify(Object.entries(sessionStorage)),
      document.cookie,
      window.location.href,
      ...opened,
      ...posted.map(({ url }) => url),
    ].join("\n");
    for (const token of provider.issued) expect(kept).not.toContain(token);
  });

  it("sends the access token with every call", async () => {
    const session = await signedIn();
    await call(session);
    expect(bearer(0)).toBe(`Bearer ${accessTokens()[0] ?? ""}`);
  });

  it("sends a call without a token while nobody is signed in", async () => {
    await call(newSession());
    expect(bearer(0)).toBeNull();
  });
});

describe("refresh", () => {
  it("refreshes once for all callers when the token is about to expire", async () => {
    const session = await signedIn();
    vi.useFakeTimers({ now: Date.now() + 260_000, toFake: ["Date"] });
    await Promise.all([call(session), call(session), call(session)]);

    expect(provider.tokenRequests).toHaveLength(2);
    expect(provider.tokenRequests[1]?.get("grant_type")).toBe("refresh_token");
    expect(provider.tokenRequests[1]?.get("refresh_token")).toBe("refresh-1");
    for (const index of [0, 1, 2]) expect(bearer(index)).toBe(`Bearer ${accessTokens()[1] ?? ""}`);
  });

  it("uses each refresh token once", async () => {
    const session = await signedIn();
    vi.useFakeTimers({ now: Date.now() + 260_000, toFake: ["Date"] });
    await call(session);
    vi.setSystemTime(Date.now() + 260_000);
    await call(session);
    expect(provider.tokenRequests.slice(1).map((form) => form.get("refresh_token"))).toEqual([
      "refresh-1",
      "refresh-2",
    ]);
  });

  it("refreshes and repeats a call once after a 401, with its body", async () => {
    const session = await signedIn();
    provider.api = () =>
      new Response(null, { status: provider.apiRequests.length === 1 ? 401 : 200 });

    const response = await call(session, "POST", '{"a":1}');

    expect(response.status).toBe(200);
    expect(provider.apiRequests).toHaveLength(2);
    expect(await provider.apiRequests[1]?.text()).toBe('{"a":1}');
    expect(bearer(1)).toBe(`Bearer ${accessTokens()[1] ?? ""}`);
  });

  it("ends the session when a fresh token is refused too", async () => {
    const session = await signedIn();
    const ended = vi.fn<(end: SessionEnd) => void>();
    session.onEnd(ended);
    provider.api = () => new Response(null, { status: 401 });

    expect((await call(session)).status).toBe(401);
    expect(provider.apiRequests).toHaveLength(2);
    expect(ended.mock.calls).toEqual([["expired"]]);
    expect(session.signedIn).toBe(false);
  });

  it("ends the session when Keycloak refuses the refresh token", async () => {
    const session = await signedIn();
    const ended = vi.fn<(end: SessionEnd) => void>();
    session.onEnd(ended);
    provider.tokenAnswers = [refused];
    vi.useFakeTimers({ now: Date.now() + 300_000, toFake: ["Date"] });

    await expect(Promise.all([call(session), call(session)])).rejects.toBeInstanceOf(SignInError);

    expect(ended.mock.calls).toEqual([["expired"]]);
    expect(provider.apiRequests).toEqual([]);
  });

  it("renews on request, sharing the refresh that is under way", async () => {
    const session = await signedIn();
    await Promise.all([session.renew(), session.renew()]);
    await call(session);
    expect(provider.tokenRequests).toHaveLength(2); // the sign-in, and one refresh
    expect(bearer(-1)).toBe(`Bearer ${accessTokens().at(-1) ?? ""}`);
  });

  it("renewing ends a session that Keycloak has ended, and does nothing with nobody signed in", async () => {
    const session = await signedIn();
    const ends: SessionEnd[] = [];
    session.onEnd((end) => ends.push(end));
    provider.tokenAnswers.push(refused);
    await expect(session.renew()).rejects.toMatchObject({ reason: "expired" });
    expect(ends).toEqual(["expired"]);
    await session.renew();
    expect(session.signedIn).toBe(false);
  });

  it("keeps the session while Keycloak is only unreachable", async () => {
    const session = await signedIn();
    const ended = vi.fn<(end: SessionEnd) => void>();
    session.onEnd(ended);
    provider.tokenAnswers = [
      () => Promise.reject(new TypeError("fetch failed")),
      () => new Response("bad gateway", { status: 502 }),
      () => Response.json({ error: "slow_down" }, { status: 429 }),
    ];
    vi.useFakeTimers({ now: Date.now() + 300_000, toFake: ["Date"] });

    for (let failure = 0; failure < 3; failure += 1)
      await expect(call(session)).rejects.toMatchObject({ reason: "unreachable" });
    expect(ended).not.toHaveBeenCalled();
    expect((await call(session)).status).toBe(200);
  });

  it("goes on with a token that still works when a refresh fails", async () => {
    const session = await signedIn();
    provider.tokenAnswers = [() => Promise.reject(new TypeError("fetch failed"))];
    vi.useFakeTimers({ now: Date.now() + 255_000, toFake: ["Date"] });
    expect((await call(session)).status).toBe(200);
  });
});

describe("sign-out", () => {
  it("ends the Keycloak session, with no token in the URL", async () => {
    const session = await signedIn();
    const ended = vi.fn<(end: SessionEnd) => void>();
    session.onEnd(ended);

    await session.signOut();

    expect(ended.mock.calls).toEqual([["signed-out"]]);
    expect(session.signedIn).toBe(false);
    expect(posted).toEqual([
      {
        url: LOGOUT,
        fields: {
          client_id: "horizon-web",
          id_token_hint: provider.issued[2],
          post_logout_redirect_uri: `${window.location.origin}/signed-out`,
        },
      },
    ]);
    expect(sessionStorage.length).toBe(0); // the next user does not start in this one's organization
  });

  it("signs the app's other tabs out", async () => {
    const [here, other] = [await signedIn(), await signedIn()];
    const ended = vi.fn<(end: SessionEnd) => void>();
    other.onEnd(ended);
    await here.signOut();
    await vi.waitFor(() => {
      expect(ended.mock.calls).toEqual([["signed-out"]]);
    });
    expect(other.signedIn).toBe(false);
  });

  it("is not undone by a refresh that was on its way", async () => {
    const session = await signedIn();
    let answer: (response: Response) => void = () => undefined;
    provider.tokenAnswers = [() => new Promise((resolve) => (answer = resolve))];
    vi.useFakeTimers({ now: Date.now() + 300_000, toFake: ["Date"] });
    const pending = call(session);
    await vi.waitFor(() => {
      expect(provider.tokenRequests).toHaveLength(2);
    });
    await session.signOut();
    answer(
      Response.json({
        access_token: "late",
        refresh_token: "late",
        token_type: "Bearer",
        expires_in: 270,
      }),
    );
    await expect(pending).rejects.toBeInstanceOf(SignInError);
    expect(session.signedIn).toBe(false);
    expect(provider.apiRequests).toEqual([]);
  });
});
