import {
  RouterProvider,
  createMemoryHistory,
  createRootRoute,
  createRoute,
  createRouter,
} from "@tanstack/react-router";
import { fireEvent, render, screen } from "@testing-library/react";
import axe from "axe-core";
import { describe, expect, it, vi } from "vitest";

import { AppShell } from "./AppShell";
import { messages } from "./messages";

const navigation = [
  { to: "/", label: "Início" },
  { to: "/other", label: "Outra" },
];

async function renderShell(path = "/") {
  const root = createRootRoute({
    component: () => (
      <AppShell navigation={navigation} themeChoice="system" onThemeChange={vi.fn()}>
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
  render(<RouterProvider router={router} />);
  await screen.findByRole("main");
}

describe("AppShell", () => {
  it("shell has no axe violations", async () => {
    await renderShell();
    const result = await axe.run(document.body, {
      runOnly: { type: "tag", values: ["wcag2a", "wcag2aa", "wcag21a", "wcag21aa", "wcag22aa"] },
      rules: { "color-contrast": { enabled: false } },
    });
    expect(result.violations.map((v) => v.id)).toEqual([]);
  });

  it("has the header, navigation and main landmarks", async () => {
    await renderShell();
    expect(screen.getByRole("banner")).toBeInTheDocument();
    expect(screen.getByRole("navigation", { name: messages.mainNavigation })).toBeInTheDocument();
    expect(screen.getByRole("main")).toContainElement(
      screen.getByRole("heading", { name: "Página" }),
    );
  });

  it("skip link moves focus to main", async () => {
    await renderShell();
    fireEvent.click(screen.getByRole("link", { name: messages.skipToContent }));
    expect(screen.getByRole("main")).toHaveFocus();
  });

  it("navigation marks the current page", async () => {
    await renderShell("/other");
    const nav = screen.getByRole("navigation", { name: messages.mainNavigation });
    const links = Object.fromEntries(
      [...nav.querySelectorAll("a")].map((a) => [a.textContent, a.getAttribute("aria-current")]),
    );
    expect(links).toEqual({ Início: null, Outra: "page" });
  });

  it("offers the theme choice", async () => {
    await renderShell();
    const group = screen.getByRole("group", { name: messages.theme.label });
    expect(group).toContainElement(
      screen.getByRole("button", { name: messages.theme.system, pressed: true }),
    );
  });
});
