import { act, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { LocaleProvider } from "@horizon/web-kit/i18n";
import { SignInError } from "@horizon/web-kit/session";
import { AUTHORIZE, axeViolations, LOGOUT } from "@horizon/web-kit/testing";
import { describe, expect, it } from "vitest";

import { SignInPage, type SignInPageKind } from "../auth/SignInPage";
import { catalogues, LOCALES } from "../i18n/locales";
import { ACME, openPortal, problem, ptBR, WEEKLY, world } from "../test/portal";
import { App } from "./App";

const heading = (name: string) => screen.findByRole("heading", { name });
const FORECAST = `/customers/${ACME}/forecasts/${WEEKLY}`;

describe("signing in to the portal", () => {
  it("leaves for the suppliers' realm as the portal's own client, asking for nothing of an organization", async () => {
    const { session, left, service } = world();
    render(<App session={session} />);

    await waitFor(() => {
      expect(left).toHaveLength(1);
    });
    const url = new URL(left[0] ?? "");
    expect(url.href.startsWith(AUTHORIZE)).toBe(true);
    expect(url.searchParams.get("client_id")).toBe("horizon-portal-web");
    expect(url.searchParams.get("scope")).toBe("openid"); // the realm refuses any other
    expect(url.searchParams.get("code_challenge_method")).toBe("S256");
    expect(service.asked).toEqual([]); // nothing is asked of the portal before
  });

  it("comes back to the forecast asked for, and keeps neither a token nor what it read", async () => {
    const { session, left, provider } = world();
    await session.signIn({ returnTo: FORECAST });
    const callback = provider.follow(left.pop() ?? "");
    window.history.replaceState(null, "", callback.pathname + callback.search);
    render(<App session={session} />);

    expect(await screen.findByRole("rowheader", { name: /ITEM-1 / })).toBeInTheDocument();
    expect(window.location.pathname).toBe(FORECAST);
    const kept = JSON.stringify([localStorage, sessionStorage, document.cookie, document.title]);
    expect(kept).toContain("horizon.locale"); // it does list what is stored
    for (const secret of [...provider.issued, "ITEM-1", "Acme", "Synthetic Packaging"])
      expect(kept + window.location.href).not.toContain(secret);
    expect(provider.apiRequests[0]?.headers.get("authorization")).toBe(
      `Bearer ${provider.issued[0] ?? ""}`,
    );
  });

  it("takes the numbers away when the session ends, and signs in again to the same page", async () => {
    const { provider, service, left } = await openPortal(FORECAST);
    await screen.findByRole("table");
    service.instead = () => problem(401, "unauthenticated");
    provider.tokenAnswers.push(() => Response.json({ error: "invalid_grant" }, { status: 400 }));
    fireEvent.click(screen.getByRole("button", { name: ptBR["lines.next"] }));

    expect(await heading(ptBR["auth.expired.title"])).toBeInTheDocument();
    expect(screen.queryByText("ITEM-1")).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: ptBR["auth.signIn"] }));
    await waitFor(() => {
      expect(left).toHaveLength(1);
    });
  });

  it("signs out here and at the identity provider", async () => {
    const { posted } = await openPortal("/");
    await screen.findByRole("link", { name: "Acme Foods" });
    act(() => {
      fireEvent.click(screen.getByRole("button", { name: ptBR["auth.signOut"] }));
    });

    expect(await heading(ptBR["auth.signedOut.title"])).toBeInTheDocument();
    expect(screen.queryByText("Acme Foods")).toBeNull();
    await waitFor(() => {
      expect(posted).toEqual([LOGOUT]);
    });
  });

  it("says why a sign-in failed, and tries again from the page asked for", async () => {
    window.history.replaceState(null, "", "/callback?error=access_denied&state=x");
    const { session } = world();
    session.complete = () => Promise.reject(new SignInError("refused", {}, FORECAST));
    render(<App session={session} />);

    expect(await heading(ptBR["auth.refused.title"])).toBeInTheDocument();
    expect(window.location.pathname).toBe(FORECAST);
  });
});

const KINDS: SignInPageKind[] = [
  "starting",
  "signed-out",
  "expired",
  "refused",
  "unreachable",
  "not_configured",
];

it.each(KINDS)("the page for %s says what the numbers are, and axe finds nothing", async (kind) => {
  render(
    <LocaleProvider locales={LOCALES} catalogues={catalogues}>
      <SignInPage kind={kind} onSignIn={() => undefined} />
    </LocaleProvider>,
  );
  expect(screen.getByText(ptBR.notAnOrder)).toBeInTheDocument();
  expect(await axeViolations()).toEqual([]);
});
