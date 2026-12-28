import { fireEvent, render, screen, within } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import contract from "virtual:api-contract";
import { axeViolations } from "@horizon/web-kit/testing";

import { App } from "../../app/App";
import { LOCALES, LOCALE_STORAGE_KEY, catalogues } from "../../i18n/locales";
import { en, ptBR } from "../../test/intl";

const asked = vi.fn(() => Promise.reject(new Error("the portal asks nothing")));

beforeEach(() => {
  localStorage.setItem(LOCALE_STORAGE_KEY, "pt-BR");
  window.history.replaceState(null, "", "/developers");
  vi.stubGlobal("fetch", asked);
});

afterEach(() => {
  expect(asked).not.toHaveBeenCalled();
  asked.mockClear();
  vi.unstubAllGlobals();
  window.history.replaceState(null, "", "/");
  localStorage.clear();
});

describe("the developer portal", () => {
  it("opens without a session, and leaves the address as it is", async () => {
    render(<App />);
    expect(
      await screen.findByRole("heading", { level: 1, name: ptBR["developers.title"] }),
    ).toBeInTheDocument();
    expect(window.location.pathname).toBe("/developers");
    expect(document.title).toBe(ptBR["developers.title"]);
  });

  it("lists every operation a key can be given, under the permission it needs", async () => {
    render(<App />);
    await screen.findByRole("heading", { level: 1 });
    expect(contract.operations.length).toBeGreaterThan(20);
    for (const permission of contract.permissions) {
      const table = screen.getByRole("table", { name: new RegExp(`${permission}$`) });
      const listed = within(table)
        .getAllByRole("rowheader")
        .map((row) => row.textContent);
      const needing = contract.operations.filter((one) => one.permission === permission);
      expect(needing).not.toHaveLength(0);
      expect(listed).toEqual(needing.map(({ method, path }) => `${method} ${path}`));
    }
  });

  it("has words for every permission a key can be given", async () => {
    render(<App />);
    await screen.findByRole("heading", { level: 1 });
    for (const permission of contract.permissions) {
      const heading = screen.getByRole("heading", { level: 3, name: new RegExp(`${permission}$`) });
      expect(heading.textContent).not.toBe(permission);
    }
  });

  it("explains each error status a key can meet", async () => {
    render(<App />);
    const table = await screen.findByRole("table", { name: ptBR["developers.errors.title"] });
    const rows = within(table)
      .getAllByRole("rowheader")
      .map((row) => row.textContent.split(" ")[0]);
    expect(rows).toEqual(contract.errorStatuses);
  });

  it("links to the contract it was built from", async () => {
    render(<App />);
    const link = await screen.findByRole("link", { name: new RegExp(contract.version) });
    expect(link).toHaveAttribute("href", "/openapi.yaml");
  });

  it.each(LOCALES)("reads in %s, with no accessibility violation", async (locale) => {
    localStorage.setItem(LOCALE_STORAGE_KEY, locale);
    render(<App />);
    const words = catalogues[locale];
    await screen.findByRole("heading", { level: 1, name: words["developers.title"] });
    expect(
      screen.getByRole("heading", { name: words["developers.errors.title"] }),
    ).toBeInTheDocument();
    expect(await axeViolations()).toEqual([]);
  });

  it("changes language", async () => {
    render(<App />);
    fireEvent.change(await screen.findByRole("combobox", { name: ptBR["shell.language"] }), {
      target: { value: "en" },
    });
    expect(
      await screen.findByRole("heading", { level: 1, name: en["developers.title"] }),
    ).toBeInTheDocument();
  });
});
