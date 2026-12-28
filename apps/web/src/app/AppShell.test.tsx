import {
  RouterProvider,
  createMemoryHistory,
  createRootRoute,
  createRoute,
  createRouter,
} from "@tanstack/react-router";
import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { axeViolations } from "@horizon/web-kit/testing";

import { ptBR, withIntl } from "../test/intl";
import { AppShell } from "./AppShell";

const navigation = [
  { to: "/", label: "Início" },
  { to: "/other", label: "Outra" },
];

const onLocaleChange = vi.fn();
const onSignOut = vi.fn();
const onSwitchOrganization = vi.fn();

async function renderShell(
  path = "/",
  signOut: (() => void) | undefined = onSignOut,
  switchOrganization?: () => void,
) {
  const root = createRootRoute({
    component: () => (
      <AppShell
        navigation={navigation}
        themeChoice="system"
        onThemeChange={vi.fn()}
        locale="pt-BR"
        onLocaleChange={onLocaleChange}
        userName="Ana Souza"
        organization="Acme Foods"
        unread={3}
        onSignOut={signOut}
        onSwitchOrganization={switchOrganization}
      >
        <h1>Página</h1>
      </AppShell>
    ),
  });
  const routes = navigation.map((item) =>
    createRoute({ getParentRoute: () => root, path: item.to }),
  );
  const router = createRouter({
    routeTree: root.addChildren(routes),
    history: createMemoryHistory({ initialEntries: [path] }),
  });
  await router.load();
  render(withIntl(<RouterProvider router={router} />));
  await screen.findByRole("main");
}

describe("AppShell", () => {
  beforeEach(() => {
    onLocaleChange.mockClear();
  });

  it("shell has no axe violations", async () => {
    await renderShell();
    expect(await axeViolations()).toEqual([]);
  });

  it("has the header, navigation and main landmarks", async () => {
    await renderShell();
    expect(screen.getByRole("banner")).toBeInTheDocument();
    expect(
      screen.getByRole("navigation", { name: ptBR["shell.mainNavigation"] }),
    ).toBeInTheDocument();
    expect(screen.getByRole("main")).toContainElement(
      screen.getByRole("heading", { name: "Página" }),
    );
  });

  it("skip link moves focus to main", async () => {
    await renderShell();
    fireEvent.click(screen.getByRole("link", { name: ptBR["shell.skipToContent"] }));
    expect(screen.getByRole("main")).toHaveFocus();
  });

  it("navigation marks the current page", async () => {
    await renderShell("/other");
    const nav = screen.getByRole("navigation", { name: ptBR["shell.mainNavigation"] });
    const links = Object.fromEntries(
      [...nav.querySelectorAll("a")].map((a) => [a.textContent, a.getAttribute("aria-current")]),
    );
    expect(links).toEqual({ Início: null, Outra: "page", [ptBR["shell.developers"]]: null });
  });

  it("shows the API version in the side navigation", async () => {
    vi.stubGlobal("fetch", () => Promise.resolve(Response.json({ version: "1.2.3" })));
    await renderShell();
    const version = await screen.findByText("Versão da API 1.2.3");
    expect(screen.getByRole("navigation")).toContainElement(version);
  });

  it("shows who is signed in, in which organization, and signs out", async () => {
    await renderShell();
    const banner = screen.getByRole("banner");
    expect(banner).toHaveTextContent("Acme Foods");
    expect(banner).toHaveTextContent(`${ptBR["shell.signedInAs"]} Ana Souza`);
    fireEvent.click(screen.getByRole("button", { name: ptBR["auth.signOut"] }));
    expect(onSignOut).toHaveBeenCalledOnce();
  });

  it("offers to switch organization only when the user has several", async () => {
    await renderShell("/", onSignOut, onSwitchOrganization);
    fireEvent.click(screen.getByRole("button", { name: ptBR["shell.switchOrganization"] }));
    expect(onSwitchOrganization).toHaveBeenCalledOnce();
    expect(await axeViolations()).toEqual([]);

    cleanup();
    await renderShell();
    expect(
      screen.queryByRole("button", { name: ptBR["shell.switchOrganization"] }),
    ).not.toBeInTheDocument();
  });

  it("offers the theme choice", async () => {
    await renderShell();
    const group = screen.getByRole("group", { name: ptBR["theme.label"] });
    expect(group).toContainElement(
      screen.getByRole("button", { name: ptBR["theme.system"], pressed: true }),
    );
  });

  it("offers each language in its own name and reports the choice", async () => {
    await renderShell();
    const select = screen.getByRole("combobox", { name: ptBR["shell.language"] });
    expect(select).toHaveValue("pt-BR");
    expect(
      [...select.querySelectorAll("option")].map((option) => [option.value, option.textContent]),
    ).toEqual([
      ["pt-BR", "Português (Brasil)"],
      ["en", "English"],
      ["es-419", "Español latinoamericano"],
    ]);
    fireEvent.change(select, { target: { value: "en" } });
    expect(onLocaleChange).toHaveBeenCalledWith("en");
  });
});
