import { fireEvent, render, screen } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { Session } from "@horizon/web-kit/session";
import { fakeProvider, type FakeProvider, ISSUER, organizationsIn } from "@horizon/web-kit/testing";

import { session as appSession } from "../auth/session";
import { run } from "../features/forecasting/fixtures";
import { LOCALE_STORAGE_KEY } from "../i18n/locales";
import { en, ptBR } from "../test/intl";
import { apiFor, meFixture } from "../test/me";
import { App } from "./App";

describe("App", () => {
  beforeEach(() => {
    localStorage.setItem(LOCALE_STORAGE_KEY, "pt-BR");
    fakeProvider().api = apiFor(meFixture()); // answers without a token, as the development identity
  });

  afterEach(() => {
    localStorage.clear();
  });

  it("renders the home page inside the shell", async () => {
    render(<App />);
    expect(
      await screen.findByRole("heading", { level: 1, name: ptBR["home.title"] }),
    ).toBeInTheDocument();
    expect(screen.getByRole("main")).toBeInTheDocument();
    expect(screen.getByRole("link", { name: ptBR["home.navLabel"] })).toHaveAttribute(
      "aria-current",
      "page",
    );
    expect(document.documentElement).toHaveAttribute("lang", "pt-BR");
  });

  it("choosing English re-renders the shell in English, sets html lang and stores the choice", async () => {
    render(<App />);
    await screen.findByRole("heading", { level: 1, name: ptBR["home.title"] });

    fireEvent.change(screen.getByRole("combobox", { name: ptBR["shell.language"] }), {
      target: { value: "en" },
    });

    expect(
      await screen.findByRole("heading", { level: 1, name: en["home.title"] }),
    ).toBeInTheDocument();
    expect(
      screen.getByRole("navigation", { name: en["shell.mainNavigation"] }),
    ).toBeInTheDocument();
    expect(document.documentElement).toHaveAttribute("lang", "en");
    expect(localStorage.getItem(LOCALE_STORAGE_KEY)).toBe("en");
  });

  it("applies the language of the profile over the browser's copy, and refreshes the copy", async () => {
    fakeProvider().api = apiFor(meFixture({ locale: "en" }));
    render(<App />);

    expect(
      await screen.findByRole("heading", { level: 1, name: en["home.title"] }),
    ).toBeInTheDocument();
    expect(localStorage.getItem(LOCALE_STORAGE_KEY)).toBe("en");
  });

  it("saves each change of the language to the profile, one at a time and in order", async () => {
    const saved: unknown[] = [];
    const answers: (() => void)[] = [];
    const others = apiFor(meFixture({ locale: "pt-BR" }));
    vi.spyOn(appSession, "fetch").mockImplementation(async (request) => {
      if (request.method !== "PUT") return others(request);
      expect(new URL(request.url).pathname).toBe("/api/v1/me/locale");
      const body: unknown = await request.json();
      saved.push(body);
      await new Promise<void>((resolve) => answers.push(resolve));
      return Response.json(body);
    });
    render(<App />);
    const select = await screen.findByRole("combobox", { name: ptBR["shell.language"] });
    fireEvent.change(select, { target: { value: "en" } });
    fireEvent.change(select, { target: { value: "es-419" } });

    await vi.waitFor(() => {
      expect(saved).toEqual([{ locale: "en" }]);
    });
    answers[0]?.();
    await vi.waitFor(() => {
      expect(saved).toEqual([{ locale: "en" }, { locale: "es-419" }]);
    });
    expect(document.documentElement).toHaveAttribute("lang", "es-419");
    vi.restoreAllMocks();
  });

  it("keeps the new language on the page when saving it fails", async () => {
    vi.spyOn(appSession, "fetch").mockImplementation((request) =>
      request.method === "PUT"
        ? Promise.reject(new TypeError("no network"))
        : Promise.resolve(apiFor(meFixture({ locale: "pt-BR" }))(request)),
    );
    render(<App />);
    const select = await screen.findByRole("combobox", { name: ptBR["shell.language"] });
    fireEvent.change(select, { target: { value: "en" } });

    expect(
      await screen.findByRole("heading", { level: 1, name: en["home.title"] }),
    ).toBeInTheDocument();
    vi.restoreAllMocks();
  });
});

describe("switching organization", () => {
  const RUN = `/forecast-runs/${run.id}?series=a`;
  const tenants: Record<string, string> = { acme: "Acme Foods", beta: "Beta Drinks" };

  let provider: FakeProvider;
  let opened: string[];
  let session: Session;

  /** A page load at `path`: nothing in memory survives it. */
  function load(path: string) {
    session.close();
    session = new Session({
      config: () => Promise.resolve({ issuer: ISSUER }),
      open: (url) => opened.push(url),
    });
    window.history.replaceState(null, "", path);
    return render(<App session={session} />);
  }

  /** Waits for the app to leave for Keycloak, and opens the callback it answers. */
  async function follow(page: ReturnType<typeof load>, redirects: number) {
    await vi.waitFor(() => {
      expect(opened).toHaveLength(redirects);
    });
    page.unmount();
    const callback = provider.follow(opened.at(-1) ?? "");
    return load(callback.pathname + callback.search);
  }

  beforeEach(() => {
    localStorage.setItem(LOCALE_STORAGE_KEY, "pt-BR");
    opened = [];
    session = new Session();
    provider = fakeProvider();
    provider.organizations = ["acme", "beta"];
    provider.choice = "acme";
    // The API client calls through the app's own session.
    vi.spyOn(appSession, "fetch").mockImplementation((request) => session.fetch(request));
    provider.api = (request) => {
      const [alias = "", ...others] = organizationsIn(request);
      const name = others.length === 0 ? tenants[alias] : undefined;
      if (name === undefined) return Response.json({ code: "unauthenticated" }, { status: 401 });
      const { pathname } = new URL(request.url);
      if (pathname === `/api/v1/forecast-runs/${run.id}`) return Response.json(run);
      if (pathname === "/api/v1/forecast-runs")
        return Response.json({ items: [{ ...run, scope: `run of ${alias}` }], next_cursor: null });
      return apiFor(meFixture({ tenant: { id: alias, name } }))(request);
    };
  });

  afterEach(() => {
    vi.restoreAllMocks();
    session.close();
    localStorage.clear();
    sessionStorage.clear();
    window.history.replaceState(null, "", "/");
  });

  it("after a switch the screen loads the new tenant's data, with the new tenant's token", async () => {
    let page = await follow(load("/forecast-runs"), 1);
    page = await follow(page, 2);
    expect(await screen.findByText(/run of acme/)).toBeInTheDocument();
    expect(screen.getByRole("banner")).toHaveTextContent("Acme Foods");

    fireEvent.click(screen.getByRole("button", { name: ptBR["shell.switchOrganization"] }));
    expect(document.body).not.toHaveTextContent(/acme/i);
    provider.choice = "beta";
    provider.apiRequests = [];
    await follow(page, 3);

    expect(await screen.findByText(/run of beta/)).toBeInTheDocument();
    expect(screen.getByRole("banner")).toHaveTextContent("Beta Drinks");
    expect(document.body).not.toHaveTextContent(/acme/i);
    const asked = provider.apiRequests.map((request) => new URL(request.url).pathname);
    expect(asked).toContain("/api/v1/forecast-runs");
    // Every request of the new page, data included, carries the new tenant's token.
    expect(provider.apiRequests.map(organizationsIn)).toEqual(asked.map(() => ["beta"]));
  });

  it("returns to the screen without the previous tenant's record", async () => {
    let page = await follow(load(RUN), 1);
    page = await follow(page, 2);
    fireEvent.click(await screen.findByRole("button", { name: ptBR["shell.switchOrganization"] }));
    provider.choice = "beta";
    await follow(page, 3);
    await screen.findByRole("heading", { name: ptBR["review.runs.title"] });
    expect(window.location.pathname + window.location.search).toBe("/forecast-runs");
  });
});
