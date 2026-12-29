import { act, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { AUTHORIZE, axeViolations, LOGOUT } from "@horizon/web-kit/testing";
import { SignInError } from "@horizon/web-kit/session";
import { afterEach, beforeEach, describe, expect, it } from "vitest";

import { SignInPage, type SignInPageKind } from "../auth/SignInPage";
import { FakeService, openConsole, PLANS, problem, ptBR, world } from "../test/console";
import { App } from "./App";
import { LocaleProvider } from "@horizon/web-kit/i18n";
import { catalogues, LOCALES } from "../i18n/locales";

beforeEach(() => {
  localStorage.setItem("horizon.locale", "pt-BR");
});

afterEach(() => {
  localStorage.clear();
  sessionStorage.clear();
  window.history.replaceState(null, "", "/");
});

const heading = (name: string) => screen.findByRole("heading", { name });

describe("signing in to the console", () => {
  it("leaves for the platform's realm as the console's own client, asking for nothing of an organization", async () => {
    window.history.replaceState(null, "", "/tenants?slug=ac");
    const { session, left, service } = world();
    render(<App session={session} />);

    await waitFor(() => {
      expect(left).toHaveLength(1);
    });
    const url = new URL(left[0] ?? "");
    expect(url.href.startsWith(AUTHORIZE)).toBe(true);
    expect(url.searchParams.get("client_id")).toBe("horizon-console-web");
    expect(url.searchParams.get("scope")).toBe("openid"); // the realm refuses any other
    expect(url.searchParams.get("code_challenge_method")).toBe("S256");
    expect(service.asked).toEqual([]); // nothing is asked of the console before
  });

  it("comes back to the page asked for, with the token in memory only", async () => {
    const { session, left, provider } = world();
    await session.signIn({ returnTo: "/tenants?slug=ac" });
    const callback = provider.follow(left.pop() ?? "");
    window.history.replaceState(null, "", callback.pathname + callback.search);
    render(<App session={session} />);

    expect(await screen.findByRole("link", { name: "acme" })).toBeInTheDocument();
    expect(window.location.pathname + window.location.search).toBe("/tenants?slug=ac");
    const kept = JSON.stringify([localStorage, sessionStorage, document.cookie]);
    expect(kept).toContain("horizon.locale"); // it does list what is stored
    expect(provider.issued).not.toHaveLength(0);
    for (const token of provider.issued) expect(kept + window.location.href).not.toContain(token);
    const [first] = provider.apiRequests;
    expect(first?.headers.get("authorization")).toBe(`Bearer ${provider.issued[0] ?? ""}`);
  });

  it("shows no screen to an account without the role, and offers the way out", async () => {
    const service = new FakeService();
    service.instead = () => problem(403, "forbidden");
    const { posted } = await openConsole("/tenants", service);

    expect(await heading(ptBR["auth.noAccess.title"])).toBeInTheDocument();
    expect(service.asked).toEqual(["GET /console/v1/plans"]);
    fireEvent.click(screen.getByRole("button", { name: ptBR["auth.signOut"] }));
    await waitFor(() => {
      expect(posted).toEqual([LOGOUT]);
    });
  });

  it("takes the screens away when the session ends, and signs in again to the same page", async () => {
    const { provider, service, left } = await openConsole("/tenants");
    await screen.findByRole("link", { name: "acme" });
    service.instead = () => problem(401, "unauthenticated");
    provider.tokenAnswers.push(() => Response.json({ error: "invalid_grant" }, { status: 400 }));
    fireEvent.click(screen.getByRole("link", { name: "acme" }));

    expect(await heading(ptBR["auth.expired.title"])).toBeInTheDocument();
    expect(screen.queryByText("Acme Foods")).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: ptBR["auth.signIn"] }));
    await waitFor(() => {
      expect(left).toHaveLength(1);
    });
  });

  it("does not open when another tab signs out while the first call is under way", async () => {
    const service = new FakeService();
    let answer: (response: Response) => void = () => undefined;
    service.instead = () =>
      new Promise((resolve) => {
        answer = resolve;
      });
    await openConsole("/tenants", service);
    await waitFor(() => {
      expect(service.asked).toHaveLength(1);
    });
    const tab = new BroadcastChannel("horizon.session"); // the app's other tabs
    tab.postMessage("signed-out");
    expect(await heading(ptBR["auth.signedOut.title"])).toBeInTheDocument();
    await act(async () => {
      answer(Response.json({ plans: PLANS }));
      await new Promise((resolve) => setTimeout(resolve, 20));
    });
    tab.close();

    expect(screen.getByRole("heading", { name: ptBR["auth.signedOut.title"] })).toBeInTheDocument();
    expect(service.asked).toHaveLength(1); // no screen is there to ask for anything
  });

  it("says when the console's service does not answer, and tries again", async () => {
    const service = new FakeService();
    service.instead = () => Promise.reject(new TypeError("fetch failed"));
    await openConsole("/tenants", service);

    expect(await heading(ptBR["auth.serviceDown.title"])).toBeInTheDocument();
    service.instead = () => undefined;
    fireEvent.click(screen.getByRole("button", { name: ptBR["auth.tryAgain"] }));
    expect(await screen.findByRole("link", { name: "acme" })).toBeInTheDocument();
  });

  it("signs out here and at the identity provider", async () => {
    const { posted } = await openConsole("/tenants");
    await screen.findByRole("link", { name: "acme" });
    act(() => {
      fireEvent.click(screen.getByRole("button", { name: ptBR["auth.signOut"] }));
    });

    expect(await heading(ptBR["auth.signedOut.title"])).toBeInTheDocument();
    await waitFor(() => {
      expect(posted).toEqual([LOGOUT]);
    });
  });

  it("says why a sign-in failed", async () => {
    window.history.replaceState(null, "", "/callback?error=access_denied&state=x");
    const { session } = world();
    session.complete = () => Promise.reject(new SignInError("refused", {}, "/tenants"));
    render(<App session={session} />);

    expect(await heading(ptBR["auth.refused.title"])).toBeInTheDocument();
    expect(window.location.pathname).toBe("/tenants");
  });
});

const KINDS: SignInPageKind[] = [
  "starting",
  "signed-out",
  "expired",
  "refused",
  "unreachable",
  "not_configured",
  "no_access",
  "service_down",
];

it.each(KINDS)("the page for %s has no accessibility violation", async (kind) => {
  render(
    <LocaleProvider locales={LOCALES} catalogues={catalogues}>
      <SignInPage kind={kind} onSignIn={() => undefined} onSignOut={() => undefined} />
    </LocaleProvider>,
  );
  expect(await axeViolations()).toEqual([]);
});
