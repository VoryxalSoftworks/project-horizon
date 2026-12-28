import { fireEvent, render, screen } from "@testing-library/react";
import { StrictMode } from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { axeViolations } from "../test/axe";
import { ptBR, withIntl } from "../test/intl";
import { apiFor, meFixture } from "../test/me";
import { ISSUER, fakeProvider, organizationsIn, type FakeProvider } from "../test/provider";
import { AuthProvider, useAccount, type AuthProviderProps } from "./AuthProvider";
import { currentPage } from "./currentPage";
import { Session, SignInError } from "./session";

let provider: FakeProvider;
let opened: string[];
let posted: string[];
let session: Session;

/** A page load: nothing in memory survives it. */
function load() {
  session.close();
  session = new Session({
    config: () => Promise.resolve({ issuer: ISSUER }),
    open: (url) => opened.push(url),
    post: (url) => posted.push(url),
  });
}

function App() {
  const { me, signOut, switchOrganization } = useAccount();
  return (
    <>
      <p>{`${me.tenant.name}: ${me.display_name ?? "-"}`}</p>
      {signOut !== undefined && <button onClick={signOut}>out</button>}
      {switchOrganization !== undefined && (
        <button
          onClick={() => {
            switchOrganization("/forecast-runs");
          }}
        >
          switch
        </button>
      )}
    </>
  );
}

function open(path: string, props: Partial<AuthProviderProps> = {}) {
  load();
  window.history.replaceState(null, "", path);
  return render(
    <StrictMode>
      {withIntl(
        <AuthProvider session={session} devServer={false} {...props}>
          <App />
        </AuthProvider>,
      )}
    </StrictMode>,
  );
}

function here(): string {
  return window.location.pathname + window.location.search + window.location.hash;
}

async function redirected(times = 1): Promise<URL> {
  await vi.waitFor(() => {
    expect(opened).toHaveLength(times);
  });
  return new URL(opened.at(-1) ?? "");
}

/** Opens `path`, is sent to Keycloak, and opens the callback it answers. */
async function signIn(path = "/") {
  open(path).unmount();
  const callback = provider.follow((await redirected(opened.length + 1)).href);
  return open(callback.pathname + callback.search);
}

function problem(status: number, code: string) {
  return () => Response.json({ code, status }, { status });
}

beforeEach(() => {
  provider = fakeProvider();
  provider.api = apiFor(meFixture());
  opened = [];
  posted = [];
  session = new Session();
});

afterEach(() => {
  session.close();
  vi.useRealTimers();
  sessionStorage.clear();
  window.history.replaceState(null, "", "/");
});

describe("AuthProvider", () => {
  it("sends a visitor to Keycloak without asking the API, and shows nothing of the app", async () => {
    open("/forecast-runs");
    expect((await redirected()).href).toContain(ISSUER);
    expect(screen.getByRole("status")).toHaveTextContent(ptBR["auth.signingIn"]);
    expect(provider.apiRequests).toEqual([]);
  });

  it("sends an organization's people to its identity provider, and then into the app", async () => {
    await signIn("/sso/acme");
    expect(new URL(opened[0] ?? "").searchParams.get("kc_idp_hint")).toBe("acme");
    expect(await screen.findByText("Acme Foods: Ana Souza")).toBeInTheDocument();
    expect(here()).toBe("/");
  });

  it("returns to the page asked for, once signed in", async () => {
    await signIn("/forecast-runs/42?series=a#chart");
    expect(await screen.findByText("Acme Foods: Ana Souza")).toBeInTheDocument();
    expect(here()).toBe("/forecast-runs/42?series=a#chart"); // no code or state left in the address
    expect(provider.tokenRequests).toHaveLength(1); // also under StrictMode, which runs effects twice
  });

  it("a user of one organization signs in once and gets no switch", async () => {
    await signIn();
    expect(await screen.findByText("Acme Foods: Ana Souza")).toBeInTheDocument();
    expect(opened).toHaveLength(1);
    expect(screen.queryByRole("button", { name: "switch" })).not.toBeInTheDocument();
  });

  it("does not loop when the account has no organization", async () => {
    provider.organizations = [];
    provider.api = problem(401, "unauthenticated");
    await signIn();

    expect(
      await screen.findByRole("heading", { name: ptBR["auth.noOrganization.title"] }),
    ).toBeInTheDocument();
    expect(opened).toHaveLength(1);
    fireEvent.click(screen.getByRole("button", { name: ptBR["auth.signOut"] }));
    await vi.waitFor(() => {
      expect(posted).toHaveLength(1);
    });
  });

  it("says when the organization is not set up", async () => {
    provider.api = problem(404, "tenant_not_found");
    await signIn();
    expect(
      await screen.findByRole("heading", { name: ptBR["auth.organizationNotSetUp.title"] }),
    ).toBeInTheDocument();
  });

  it.each([
    ["answers 503", problem(503, "identity_unavailable")],
    ["is unreachable", () => Promise.reject(new TypeError("fetch failed"))],
  ])("offers to try again when the API %s, without a new sign-in", async (_, api) => {
    provider.api = api;
    await signIn();
    const retry = await screen.findByRole("button", { name: ptBR["auth.tryAgain"] });
    provider.api = apiFor(meFixture());
    fireEvent.click(retry);
    expect(await screen.findByText("Acme Foods: Ana Souza")).toBeInTheDocument();
    expect(opened).toHaveLength(1);
  });

  it("keeps the page asked for when the sign-in fails on its way back", async () => {
    provider.tokenAnswers = [() => new Response("bad gateway", { status: 502 })];
    await signIn("/forecast-runs/42");
    fireEvent.click(await screen.findByRole("button", { name: ptBR["auth.tryAgain"] }));
    const callback = provider.follow((await redirected(2)).href);
    open(callback.pathname + callback.search);
    await screen.findByText("Acme Foods: Ana Souza");
    expect(here()).toBe("/forecast-runs/42");
  });

  it("says the session ended when that shows on trying again", async () => {
    provider.api = problem(503, "identity_unavailable");
    await signIn();
    const retry = await screen.findByRole("button", { name: ptBR["auth.tryAgain"] });
    provider.tokenAnswers = [() => Response.json({ error: "invalid_grant" }, { status: 400 })];
    vi.useFakeTimers({ now: Date.now() + 300_000, toFake: ["Date"] });
    fireEvent.click(retry);
    expect(
      await screen.findByRole("heading", { name: ptBR["auth.expired.title"] }),
    ).toBeInTheDocument();
  });

  it("never returns to another site", async () => {
    await signIn("/forecast-runs");
    window.history.replaceState(null, "", `${window.location.origin}//evil.example/x`);
    expect(currentPage()).toBe("/evil.example/x");
  });

  it("offers a new sign-in when a callback belongs to none", async () => {
    open("/callback?state=x&code=y");
    expect(
      await screen.findByRole("heading", { name: ptBR["auth.refused.title"] }),
    ).toBeInTheDocument();
    expect(opened).toEqual([]);
    expect(here()).toBe("/");
    fireEvent.click(screen.getByRole("button", { name: ptBR["auth.tryAgain"] }));
    await redirected();
  });

  it("offers to sign in again when the session ends, and returns to the same page", async () => {
    await signIn("/forecast-runs");
    await screen.findByText("Acme Foods: Ana Souza");
    provider.api = problem(401, "unauthenticated");
    await session.fetch(new Request(`${window.location.origin}/api/v1/thing`));

    expect(
      await screen.findByRole("heading", { name: ptBR["auth.expired.title"] }),
    ).toBeInTheDocument();
    expect(screen.queryByText("Acme Foods: Ana Souza")).not.toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: ptBR["auth.signIn"] }));
    const callback = provider.follow((await redirected(2)).href);
    provider.api = apiFor(meFixture());
    open(callback.pathname + callback.search);
    await screen.findByText("Acme Foods: Ana Souza");
    expect(here()).toBe("/forecast-runs");
  });

  it("signs out: nothing of the app stays on screen", async () => {
    await signIn();
    fireEvent.click(await screen.findByRole("button", { name: "out" }));
    expect(
      await screen.findByRole("heading", { name: ptBR["auth.signedOut.title"] }),
    ).toBeInTheDocument();
    expect(screen.queryByText("Acme Foods: Ana Souza")).not.toBeInTheDocument();
    expect(posted).toHaveLength(1);
  });

  it("the signed-out page does not sign in by itself, and has no axe violations", async () => {
    open("/signed-out");
    expect(
      await screen.findByRole("heading", { name: ptBR["auth.signedOut.title"] }),
    ).toBeInTheDocument();
    expect(await axeViolations()).toEqual([]);
    expect(opened).toEqual([]);
    fireEvent.click(screen.getByRole("button", { name: ptBR["auth.signIn"] }));
    const callback = provider.follow((await redirected()).href);
    open(callback.pathname + callback.search);
    await screen.findByText("Acme Foods: Ana Souza");
    expect(here()).toBe("/");
  });
});

describe("a user of several organizations", () => {
  const tenants: Record<string, string> = { acme: "Acme Foods", beta: "Beta Drinks" };

  /** Follows the last redirect: the page Keycloak opens next. */
  function follow() {
    const callback = provider.follow(opened.at(-1) ?? "");
    return open(callback.pathname + callback.search);
  }

  /** Opens `path`: Keycloak is asked who the user is, then for one organization. */
  async function enter(path = "/") {
    const before = opened.length;
    const page = await signIn(path);
    await redirected(before + 2);
    page.unmount();
    return follow();
  }

  beforeEach(() => {
    provider.organizations = ["acme", "beta"];
    provider.choice = "acme";
    provider.api = (request) => {
      const named = organizationsIn(request);
      const name = named.length === 1 ? tenants[named[0] ?? ""] : undefined;
      if (name === undefined) return problem(401, "unauthenticated")();
      return apiFor(meFixture({ tenant: { id: "t", name } }))(request);
    };
  });

  it("a user of several organizations signs in to one of them and can switch", async () => {
    await enter("/forecast-runs");
    expect(await screen.findByText("Acme Foods: Ana Souza")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "switch" })).toBeInTheDocument();
    expect(here()).toBe("/forecast-runs");
    expect(opened).toHaveLength(2);
    // The token that names both organizations never reaches the API.
    expect(provider.apiRequests.map(organizationsIn)).toEqual([["acme"]]);
  });

  it("keeps the switch after a reload, in the organization last used", async () => {
    (await enter()).unmount();
    provider.choice = "beta"; // not asked
    await enter();
    expect(await screen.findByText("Acme Foods: Ana Souza")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "switch" })).toBeInTheDocument();
  });

  it("switching asks Keycloak for the choice, with nothing of the app on screen and no token kept", async () => {
    const page = await enter("/forecast-runs/42?series=a");
    fireEvent.click(await screen.findByRole("button", { name: "switch" }));
    expect(screen.queryByText("Acme Foods: Ana Souza")).not.toBeInTheDocument();
    expect(screen.getByRole("status")).toHaveTextContent(ptBR["auth.signingIn"]);
    expect(session.signedIn).toBe(false);
    expect((await redirected(3)).searchParams.get("scope")).toBe("openid profile organization");

    page.unmount();
    provider.choice = "beta";
    follow();
    expect(await screen.findByText("Beta Drinks: Ana Souza")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "switch" })).toBeInTheDocument();
    expect(here()).toBe("/forecast-runs");
  });

  it("offers to try again when Keycloak can't be reached for the switch", async () => {
    await enter("/forecast-runs/42");
    const button = await screen.findByRole("button", { name: "switch" });
    vi.spyOn(session, "switchOrganization").mockRejectedValue(new SignInError("unreachable"));
    fireEvent.click(button);
    fireEvent.click(await screen.findByRole("button", { name: ptBR["auth.tryAgain"] }));
    expect(here()).toBe("/forecast-runs");
    expect(await screen.findByText("Acme Foods: Ana Souza")).toBeInTheDocument();
  });

  it("a page restored by Back is loaded again", async () => {
    await enter();
    fireEvent.click(await screen.findByRole("button", { name: "switch" }));
    await redirected(3);
    // The browser shows the page it left as it was: "signing in", with nothing under way.
    window.dispatchEvent(new PageTransitionEvent("pageshow", { persisted: true }));
    expect((await redirected(4)).searchParams.get("scope")).toBe("openid profile organization:*");
  });

  it("a restored page that was not signing in is left as it was", async () => {
    open("/signed-out");
    await screen.findByRole("heading", { name: ptBR["auth.signedOut.title"] });
    window.dispatchEvent(new PageTransitionEvent("pageshow", { persisted: true }));
    expect(screen.getByRole("heading", { name: ptBR["auth.signedOut.title"] })).toBeInTheDocument();
    expect(opened).toEqual([]);
  });
});

describe("the dev server", () => {
  it("runs as the development tenant, without Keycloak, when the API has one", async () => {
    provider.api = apiFor(meFixture({ display_name: null }));
    open("/", { devServer: true });
    expect(await screen.findByText("Acme Foods: -")).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "out" })).not.toBeInTheDocument();
    expect(opened).toEqual([]);
    expect(provider.apiRequests[0]?.headers.get("authorization")).toBeNull();
  });

  it("tries the development tenant again when the API was not up yet", async () => {
    provider.api = () => new Response(null, { status: 500 });
    open("/", { devServer: true });
    const retry = await screen.findByRole("button", { name: ptBR["auth.tryAgain"] });
    provider.api = apiFor(meFixture());
    fireEvent.click(retry);
    expect(await screen.findByText("Acme Foods: Ana Souza")).toBeInTheDocument();
    expect(opened).toEqual([]);
  });

  it("signs in through Keycloak when it has none", async () => {
    provider.api = problem(401, "unauthenticated");
    open("/forecast-runs", { devServer: true });
    expect((await redirected()).href).toContain(ISSUER);
  });
});
