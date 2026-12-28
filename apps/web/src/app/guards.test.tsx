import { createMemoryHistory } from "@tanstack/react-router";
import { render, screen } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it } from "vitest";

import { AuthProvider } from "../auth/AuthProvider";
import type { Me } from "../auth/me";
import { I18nProvider } from "../i18n/I18nProvider";
import { LOCALE_STORAGE_KEY } from "../i18n/locales";
import { ptBR } from "../test/intl";
import { apiFor, meFixture } from "../test/me";
import { RouterProvider } from "@tanstack/react-router";
import { Session } from "@horizon/web-kit/session";
import { fakeProvider, type FakeProvider } from "@horizon/web-kit/testing";
import { createAppRouter } from "./router";

let provider: FakeProvider;
let session: Session;

function open(path: string, me: Me) {
  provider.api = apiFor(me);
  const router = createAppRouter(createMemoryHistory({ initialEntries: [path] }));
  render(
    <I18nProvider>
      <AuthProvider session={session} devServer>
        <RouterProvider router={router} />
      </AuthProvider>
    </I18nProvider>,
  );
  return router;
}

function asked(): string[] {
  return provider.apiRequests.map((request) => new URL(request.url).pathname);
}

const noAccess = meFixture({ roles: ["another"], permissions: ["comments.write"] });
const noRole = meFixture({ roles: [], permissions: [] });

beforeEach(() => {
  localStorage.setItem(LOCALE_STORAGE_KEY, "pt-BR");
  provider = fakeProvider();
  session = new Session();
});

afterEach(() => {
  session.close();
  localStorage.clear();
});

describe("route guards", () => {
  it("opens a screen to a user who holds its permission", async () => {
    open("/forecast-runs", meFixture());
    expect(
      await screen.findByRole("heading", { name: ptBR["review.runs.title"] }),
    ).toBeInTheDocument();
    expect(screen.getByRole("link", { name: ptBR["review.navLabel"] })).toBeInTheDocument();
    expect(asked()).toContain("/api/v1/forecast-runs");
  });

  it.each(["/forecast-runs", "/forecast-runs/42"])(
    "says %s is not open to a user without it, and asks the API nothing",
    async (path) => {
      const router = open(path, noAccess);
      expect(
        await screen.findByRole("heading", { name: ptBR["access.denied.title"] }),
      ).toBeInTheDocument();
      expect(screen.queryByRole("link", { name: ptBR["review.navLabel"] })).not.toBeInTheDocument();
      expect(router.state.location.pathname).toBe(path); // the address stays, to ask for access with
      expect(asked().filter((called) => called.startsWith("/api/v1/forecast-runs"))).toEqual([]);
    },
  );

  it("tells a user with no role whom to ask", async () => {
    open("/", noRole);
    expect(await screen.findByText(ptBR["home.noRole"])).toBeInTheDocument();
    expect(screen.queryByRole("link", { name: ptBR["review.navLabel"] })).not.toBeInTheDocument();
  });

  it("does not say so to a user with one", async () => {
    open("/", meFixture());
    expect(await screen.findByRole("heading", { name: ptBR["home.title"] })).toBeInTheDocument();
    expect(screen.queryByText(ptBR["home.noRole"])).not.toBeInTheDocument();
  });

  it("every route says who may open it", () => {
    const router = createAppRouter(createMemoryHistory());
    const silent = Object.values(router.routesById)
      .filter((route) => route.options.staticData?.openTo === undefined)
      .map((route) => route.id);
    expect(silent).toEqual([]);
  });
});
