import { cleanup, fireEvent, render, screen, within } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import { axeViolations } from "@horizon/web-kit/testing";

import { ptBR, withIntl } from "../../test/intl";
import { withRouter } from "../../test/router";
import type { Batch, DqReport as Report } from "./api";
import { DqReport } from "./DqReport";
import { batch, report, series } from "./fixtures";

function open(change: Partial<Report> = {}, of: Partial<Batch> = {}) {
  const fetch = vi.fn((request: Request) => {
    const url = new URL(request.url);
    if (!url.pathname.endsWith("/series"))
      return Promise.resolve(Response.json({ ...report, ...change }));
    return Promise.resolve(
      Response.json(
        url.searchParams.has("cursor")
          ? { items: [series("B-2")], next_cursor: null }
          : { items: [series("A-1")], next_cursor: "next" },
      ),
    );
  });
  vi.stubGlobal("fetch", fetch);
  render(withIntl(withRouter(<DqReport batch={{ ...batch, ...of }} />)));
  return fetch;
}

const SNAPSHOT = "01a2a000-0000-7000-8000-000000000004";

const region = (title: string) => screen.findByRole("region", { name: title });

describe("DqReport", () => {
  it("shows the findings of a loaded batch, the totals, and where to browse the data", async () => {
    open({}, { snapshot_id: SNAPSHOT });
    const card = await region(ptBR["data.report.title"]);
    const [first, second] = within(card).getAllByRole("listitem");
    expect(first).toHaveTextContent("Faltam 12 períodos no meio das séries."); // warnings before information
    expect(first).toHaveTextContent(ptBR["data.report.severity.warning"]);
    expect(second).toHaveTextContent(
      "Quantidade: valor negativo, tratado como devolução. 1 linha: 5",
    );
    expect(within(card).getByRole("link", { name: ptBR["data.report.browse"] })).toHaveAttribute(
      "href",
      `/data?snapshot=${SNAPSHOT}`,
    );
    const totals = await region(ptBR["data.report.totals"]);
    expect(within(totals).getByText("1.212")).toBeInTheDocument();
    expect(await screen.findByRole("cell", { name: "A-1" })).toBeInTheDocument();
    expect(await axeViolations()).toEqual([]);
  });

  it("pages through the series with the most missing periods", async () => {
    open();
    const row = (await screen.findByRole("cell", { name: "A-1" })).closest("tr");
    expect(row).toHaveTextContent("A-1SP05/01/202614/12/2026507432");
    fireEvent.click(screen.getByRole("button", { name: ptBR["common.more"] }));
    expect(await screen.findByRole("cell", { name: "B-2" })).toBeInTheDocument();
    expect(screen.getByRole("cell", { name: "A-1" })).toBeInTheDocument();
  });

  it("says why a batch is quarantined, without totals while its grain is broken", async () => {
    const fetch = open(
      {
        findings: [
          {
            rule: "duplicate_at_grain",
            severity: "blocking",
            column: null,
            count: 12,
            first_rows: [0, 1],
          },
        ],
        totals: null,
        series_listed: 0,
      },
      { status: "quarantined" },
    );
    const item = await screen.findByRole("listitem");
    expect(item).toHaveTextContent(ptBR["data.report.severity.blocking"]);
    expect(item).toHaveTextContent("12 linhas: 2, 3 e …");
    expect(screen.queryByText(ptBR["data.report.totals"])).not.toBeInTheDocument();
    expect(screen.queryByRole("link")).not.toBeInTheDocument(); // nothing was loaded
    expect(fetch).toHaveBeenCalledTimes(1);
  });

  it("says that nothing was found, and lists no series without gaps", async () => {
    const totals = { ...(report.totals as NonNullable<Report["totals"]>), missing: 0 };
    open({ findings: [], totals });
    expect(await screen.findByText(ptBR["data.report.clean"])).toBeInTheDocument();
    expect(screen.queryByText(ptBR["data.report.series"])).not.toBeInTheDocument();
  });

  it("says where the periods with an unusual total start", async () => {
    open({
      findings: [
        {
          rule: "distribution_shift",
          severity: "warning",
          column: "period_start",
          count: 2,
          first_rows: [4, 9],
        },
      ],
    });
    expect(await screen.findByRole("listitem")).toHaveTextContent(
      "O total de 2 períodos foge muito dos períodos anteriores. A partir das linhas 6 e 11",
    );
    expect(screen.getByText(ptBR["data.upload.lines"])).toBeInTheDocument();
  });

  it("shows the report of a batch that failed after its check, and nothing for one without", async () => {
    open({}, { status: "failed" });
    expect(await region(ptBR["data.report.title"])).toBeInTheDocument();
    cleanup();
    const fetch = vi.fn(() =>
      Promise.resolve(Response.json({ code: "dq_report_not_found" }, { status: 404 })),
    );
    vi.stubGlobal("fetch", fetch);
    render(withIntl(withRouter(<DqReport batch={{ ...batch, status: "failed" }} />)));
    await vi.waitFor(() => {
      expect(fetch).toHaveBeenCalled();
    });
    await new Promise((resolve) => setTimeout(resolve, 20));
    expect(screen.queryByRole("alert")).not.toBeInTheDocument();
  });

  it("shows a rule it has no words for", async () => {
    open({
      findings: [
        { rule: "a_new_rule", severity: "warning", column: "quantity", count: 2, first_rows: [] },
      ],
    });
    expect(await screen.findByRole("listitem")).toHaveTextContent(
      "Quantidade: valores que não passaram na verificação. 2 linhas.",
    );
  });

  it("says that the report is not ready", async () => {
    vi.stubGlobal("fetch", () =>
      Promise.resolve(Response.json({ code: "dq_report_not_found" }, { status: 404 })),
    );
    render(withIntl(withRouter(<DqReport batch={batch} />)));
    expect(await screen.findByRole("alert")).toHaveTextContent(
      ptBR["data.error.dq_report_not_found"],
    );
  });
});
