import { fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";

import { axeViolations } from "../../test/axe";
import { ptBR, withIntl } from "../../test/intl";
import { withRouter } from "../../test/router";
import type { GrainReadiness } from "./api";
import { DataBrowserPage } from "./DataBrowserPage";
import { grain, row } from "./fixtures";

const OTHER = "01a2a000-0000-7000-8000-000000000005";

function open(grains: GrainReadiness[], rows: (url: URL) => Response) {
  const asked: URL[] = [];
  vi.stubGlobal("fetch", (request: Request) => {
    const url = new URL(request.url);
    if (url.pathname === "/api/v1/data-readiness")
      return Promise.resolve(Response.json({ score: 82, as_of: "2026-12-23", grains }));
    asked.push(url);
    return Promise.resolve(rows(url));
  });
  render(withIntl(withRouter(<DataBrowserPage />)));
  return asked;
}

const page = (items: unknown[], next_cursor: string | null = null) =>
  Response.json({ items, next_cursor });

describe("DataBrowserPage", () => {
  it("shows how ready the data is, and its rows a page at a time", async () => {
    const missing = row("B-2", { quantity: null, observation_state: "missing" });
    open([grain()], (url) =>
      url.searchParams.get("cursor") === "next" ? page([missing]) : page([row("A-1")], "next"),
    );

    const card = await screen.findByRole("region", { name: ptBR["data.readiness.title"] });
    expect(card).toHaveTextContent("82 de 100");
    expect(card).toHaveTextContent("75%");
    expect(card).toHaveTextContent(ptBR["data.readiness.unmeasured"]);
    expect(card).toHaveTextContent("06/01/2025 a 14/12/2026");
    const first = (await screen.findByRole("cell", { name: "A-1" })).closest("tr");
    expect(first).toHaveTextContent("A-1SP14/12/20261.234,5–Registrado");
    expect(await axeViolations()).toEqual([]);

    fireEvent.click(screen.getByRole("button", { name: ptBR["data.more"] }));
    const second = (await screen.findByRole("cell", { name: "B-2" })).closest("tr");
    expect(second).toHaveTextContent("––Sem registro"); // a missing period is never a zero
    expect(screen.getByRole("cell", { name: "A-1" })).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: ptBR["data.more"] })).not.toBeInTheDocument();
  });

  it("searches by code after a pause, and says when nothing is found", async () => {
    const asked = open([grain()], (url) =>
      page(url.searchParams.has("search") ? [] : [row("A-1")]),
    );
    const field = await screen.findByRole("textbox", { name: ptBR["data.browser.search"] });
    await screen.findByRole("cell", { name: "A-1" });
    fireEvent.change(field, { target: { value: " z" } });
    fireEvent.change(field, { target: { value: " zz " } });

    expect(await screen.findByText(ptBR["data.browser.none"])).toBeInTheDocument();
    expect(asked.map((url) => url.searchParams.get("search"))).toEqual([null, "zz"]);
  });

  it("changes to the rows of another grain", async () => {
    const other = grain({ snapshot_id: OTHER, grain: { keys: ["item_code"], bucket: "month" } });
    const asked = open([grain(), other], () => page([row("A-1")]));
    const choice = await screen.findByRole("combobox", { name: ptBR["data.browser.grain"] });
    expect(
      within(choice)
        .getAllByRole("option")
        .map((one) => one.textContent),
    ).toEqual(["Por semana: Código do item e Código do local", "Por mês: Código do item"]);
    fireEvent.change(choice, { target: { value: OTHER } });
    await waitFor(() => {
      expect(asked.at(-1)?.pathname).toBe(`/api/v1/demand-snapshots/${OTHER}/rows`);
    });
  });

  it("offers to try again while the rows are not loaded yet", async () => {
    let loaded = false;
    open([grain()], () =>
      loaded
        ? page([row("A-1")])
        : Response.json({ code: "snapshot_not_projected" }, { status: 409 }),
    );
    expect(await screen.findByRole("alert")).toHaveTextContent(
      ptBR["data.error.snapshot_not_projected"],
    );
    loaded = true;
    fireEvent.click(screen.getByRole("button", { name: ptBR["data.browser.retry"] }));
    expect(await screen.findByRole("cell", { name: "A-1" })).toBeInTheDocument();
    expect(screen.queryByRole("alert")).not.toBeInTheDocument();
  });

  it("tells a tenant without data where to start", async () => {
    const asked = open([], () => page([]));
    expect(await screen.findByText(ptBR["data.browser.empty"])).toBeInTheDocument();
    expect(screen.getByRole("link", { name: ptBR["data.browser.uploads"] })).toHaveAttribute(
      "href",
      "/data/uploads",
    );
    expect(asked).toEqual([]);
  });
});
