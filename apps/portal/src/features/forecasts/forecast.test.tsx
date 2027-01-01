import { fireEvent, screen, waitFor, within } from "@testing-library/react";
import { axeViolations } from "@horizon/web-kit/testing";
import { describe, expect, it } from "vitest";

import {
  ACME,
  FakeService,
  forecast,
  line,
  openPortal,
  problem,
  ptBR,
  WEEKLY,
} from "../../test/portal";

const PATH = `/customers/${ACME}/forecasts/${WEEKLY}`;
const next = () => screen.getByRole("button", { name: ptBR["lines.next"] });
const previous = () => screen.getByRole("button", { name: ptBR["lines.previous"] });
const firstRow = (place: number) =>
  screen.findByRole("rowheader", { name: `ITEM-${String(place)} Caixa ${String(place)}` });
const texts = (row: HTMLElement | undefined) =>
  [...(row?.children ?? [])].map((each) => each.textContent.replaceAll(/\s/g, " ").trim());

describe("a forecast", () => {
  it("is a table with a name, a column for each period and a row for each item", async () => {
    await openPortal(PATH);

    const table = await screen.findByRole("table", {
      name: "Embalagens por semana: demanda esperada de cada item, por período",
    });
    const rows = within(table).getAllByRole("row");
    expect(rows).toHaveLength(201);
    expect(texts(rows[0])).toEqual([
      "Item",
      "Seu código",
      "Unidade",
      "4 – 10 de jan. de 2027",
      "11 – 17 de jan. de 2027",
    ]);
    expect(texts(rows[1])).toEqual(["ITEM-1 Caixa 1", "–", "CX", "1", "1.234,5"]);
    expect(within(table).getAllByRole("columnheader")).toHaveLength(5);
    expect(screen.getByRole("heading", { level: 1 })).toHaveTextContent("Embalagens por semana");
    // A keyboard scrolls it.
    expect(screen.getByRole("region", { name: /^Embalagens por semana/ })).toHaveAttribute(
      "tabindex",
      "0",
    );
  });

  it("says each location when the customer shows them one by one, and the supplier's own code", async () => {
    const service = new FakeService();
    service.forecasts = [forecast({ by_location: true, lines: 1 })];
    const place = { location_code: "CD-1", location_name: "Campinas" };
    service.lines = [line(1, { ...place, own_code: "MINE-7", description: null, unit: null })];
    await openPortal(PATH, service);

    const table = await screen.findByRole("table", { name: /de cada item em cada local/ });
    const rows = within(table).getAllByRole("row");
    expect(texts(rows[0]).slice(0, 4)).toEqual(["Item", "Seu código", "Local", "Unidade"]);
    expect(texts(rows[1]).slice(0, 4)).toEqual(["ITEM-1", "MINE-7", "CD-1 Campinas", "–"]);
    expect(await axeViolations()).toEqual([]);
  });
});

it("says that a forecast has no numbers, and not that it was withdrawn", async () => {
  const service = new FakeService();
  service.forecasts = [forecast({ lines: 0 })];
  service.lines = [];
  await openPortal(PATH, service);
  expect(await screen.findByText(ptBR["lines.none"])).toBeInTheDocument();
  expect(screen.queryByText(ptBR["lines.gone"])).toBeNull();
});

describe("the pages of a forecast", () => {
  it("go to the last line and back, draw one page at a time, and keep the focus", async () => {
    const { service } = await openPortal(PATH);
    await firstRow(1);
    const button = next();
    button.focus();
    expect(screen.getByRole("status")).toHaveTextContent("Linhas 1 a 200 de 450");
    expect(previous()).toHaveAttribute("aria-disabled", "true");

    fireEvent.click(button);
    await firstRow(201);
    expect(screen.getAllByRole("rowheader")).toHaveLength(200);
    expect(screen.getByRole("status")).toHaveTextContent("Linhas 201 a 400 de 450");
    fireEvent.click(button);
    await firstRow(401);
    expect(screen.getByRole("status")).toHaveTextContent("Linhas 401 a 450 de 450");
    expect(button).toHaveFocus();
    expect(button).toHaveAttribute("aria-disabled", "true");

    const asked = service.asked.length;
    fireEvent.click(button); // the last page: nothing more to ask
    fireEvent.click(previous());
    await firstRow(201);
    fireEvent.click(next());
    await firstRow(401);
    expect(service.asked).toHaveLength(asked); // what was read is not asked for again
  });

  it("say why a page did not come, keep the one before, and ask again", async () => {
    const { service } = await openPortal(PATH);
    await firstRow(1);
    service.instead = () => problem(503, "identity_unavailable");
    fireEvent.click(next());
    expect(await screen.findByRole("alert")).toHaveTextContent(ptBR["error.generic"]);
    expect(await firstRow(1)).toBeInTheDocument();
    service.instead = () => undefined;
    fireEvent.click(next());
    expect(await firstRow(201)).toBeInTheDocument();
    expect(screen.queryByRole("alert")).toBeNull();
  });
});

describe("a forecast that the customer replaced or withdrew", () => {
  it.each([
    ["before its first page", 0],
    ["between two pages", 1],
  ])("says so %s, instead of an empty table", async (_, pages) => {
    const service = new FakeService();
    if (pages === 0) service.lines = [];
    await openPortal(PATH, service);
    if (pages === 1) {
      await firstRow(1);
      service.lines = [];
      next().focus();
      fireEvent.click(next());
    }

    const words = await screen.findByText(ptBR["lines.gone"]);
    expect(screen.queryByRole("table")).toBeNull();
    expect(words).toHaveFocus();
    expect(await axeViolations()).toEqual([]);
    fireEvent.click(screen.getByRole("link", { name: ptBR["lines.goneBack"] }));
    await waitFor(() => {
      expect(window.location.pathname).toBe(`/customers/${ACME}`);
    });
  });

  it("is not there when its address is opened later", async () => {
    const service = new FakeService();
    service.forecasts = [];
    await openPortal(PATH, service);
    expect(await screen.findByRole("alert")).toHaveTextContent(
      ptBR["error.supplier_copy_not_found"],
    );
    expect(service.asked.filter((one) => one.includes("/lines"))).toEqual([]);
  });
});
