import { fireEvent, render, screen } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it } from "vitest";

import { LOCALE_STORAGE_KEY } from "../i18n/locales";
import { en, ptBR } from "../test/intl";
import { apiFor, meFixture } from "../test/me";
import { fakeProvider } from "../test/provider";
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
});
