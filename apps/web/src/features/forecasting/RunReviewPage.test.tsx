import { fireEvent, render, screen } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import { axeViolations } from "@horizon/web-kit/testing";

import { ptBR, withIntl } from "../../test/intl";
import { chart, run, RUN_ID } from "./fixtures";
import { RunReviewPage, SEARCH_DELAY_MS } from "./RunReviewPage";

vi.mock("echarts/core", () => ({
  use: vi.fn(),
  init: () => ({ setOption: vi.fn(), resize: vi.fn(), dispose: vi.fn() }),
}));

function stubApi(review = run) {
  const fetch = vi.fn((request: Request) => {
    const path = new URL(request.url).pathname;
    if (path === `/api/v1/forecast-runs/${RUN_ID}`) return Promise.resolve(Response.json(review));
    if (path === "/api/v1/forecast-runs")
      return Promise.resolve(Response.json({ items: [review], next_cursor: null }));
    if (path === `/api/v1/forecast-runs/${RUN_ID}/series`)
      return Promise.resolve(Response.json({ items: [chart.series], next_cursor: null }));
    return Promise.resolve(Response.json(chart));
  });
  vi.stubGlobal("fetch", fetch);
  return fetch;
}

describe("RunReviewPage", () => {
  it("shows the manifest, the error at the decision lag and the first series' chart", async () => {
    stubApi();
    render(withIntl(<RunReviewPage runId={RUN_ID} />));

    expect(await screen.findByText(run.snapshot_id)).toBeInTheDocument();
    expect(screen.getByText("21,4%")).toBeInTheDocument(); // WAPE, in pt-BR
    expect(screen.getByText("-3,1%")).toBeInTheDocument(); // bias
    expect(screen.getByText("35%")).toBeInTheDocument(); // seasonal naive's WAPE
    expect(await screen.findByRole("heading", { name: "A · SP" })).toBeInTheDocument();
    expect(await screen.findByTestId("series-chart", {}, { timeout: 10_000 })).toBeInTheDocument(); // a lazy import
    expect(screen.getByRole("button", { name: ptBR["review.export.action"] })).toBeInTheDocument();
    expect(await axeViolations()).toEqual([]);
  });

  it("searches the series by code after a pause", async () => {
    const fetch = stubApi();
    render(withIntl(<RunReviewPage runId={RUN_ID} />));
    const field = await screen.findByRole("textbox", { name: ptBR["review.series.search"] });

    fireEvent.change(field, { target: { value: "sp" } });
    await new Promise((resolve) => setTimeout(resolve, SEARCH_DELAY_MS + 50));

    const searched = fetch.mock.calls
      .map(([request]) => new URL(request.url))
      .find((url) => url.searchParams.has("search"));
    expect(searched?.searchParams.get("search")).toBe("sp");
  });

  it("says so when the run's series are not available yet", async () => {
    stubApi({ ...run, projected: false, accuracy: null });
    render(withIntl(<RunReviewPage runId={RUN_ID} />));

    expect(await screen.findByText(ptBR["review.error.run_not_projected"])).toBeInTheDocument();
    expect(screen.getByText(ptBR["review.accuracy.none"])).toBeInTheDocument();
  });

  it("says the run is not found", async () => {
    vi.stubGlobal("fetch", () =>
      Promise.resolve(
        Response.json({ code: "run_not_found", title: "Forecast run not found" }, { status: 404 }),
      ),
    );
    render(withIntl(<RunReviewPage runId={RUN_ID} />));

    expect(await screen.findByRole("alert")).toHaveTextContent(ptBR["review.error.run_not_found"]);
  });

  it("loads the next page of series on request", async () => {
    const other = { ...chart.series, series_id: "7", item_code: "B" };
    const fetch = vi.fn((request: Request) => {
      const url = new URL(request.url);
      if (url.pathname === `/api/v1/forecast-runs/${RUN_ID}`)
        return Promise.resolve(Response.json(run));
      if (url.pathname === "/api/v1/forecast-runs")
        return Promise.resolve(Response.json({ items: [run], next_cursor: null }));
      if (url.pathname.endsWith("/series"))
        return Promise.resolve(
          Response.json(
            url.searchParams.get("cursor") === "next"
              ? { items: [other], next_cursor: null }
              : { items: [chart.series], next_cursor: "next" },
          ),
        );
      return Promise.resolve(Response.json(chart));
    });
    vi.stubGlobal("fetch", fetch);
    render(withIntl(<RunReviewPage runId={RUN_ID} />));

    fireEvent.click(await screen.findByRole("button", { name: ptBR["review.more"] }));

    expect(await screen.findByRole("button", { name: "B · SP" })).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "A · SP" })).toBeInTheDocument(); // the first page stays
    expect(screen.queryByRole("button", { name: ptBR["review.more"] })).not.toBeInTheDocument();
  });
});
