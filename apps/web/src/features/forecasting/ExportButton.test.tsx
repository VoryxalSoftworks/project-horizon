import { fireEvent, render, screen } from "@testing-library/react";
import { StrictMode } from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { ptBR, withIntl } from "../../test/intl";
import type { Export } from "./api";
import { ExportButton, POLL_LIMIT, POLL_MS } from "./ExportButton";
import { RUN_ID } from "./fixtures";

const EXPORT_ID = "9a1b2c3d-0000-4000-8000-000000000151";

function exported(status: string, error_code: string | null = null): Export {
  return {
    id: EXPORT_ID,
    run_id: RUN_ID,
    kind: "forecast",
    format: "xlsx",
    status,
    rows: null,
    bytes: null,
    sha256: null,
    error_code,
    created_at: "2026-12-13T10:00:00Z",
    finished_at: null,
    expires_at: "2026-12-20T10:00:00Z",
  };
}

function stubApi(answers: (request: Request) => Response) {
  const fetch = vi.fn((request: Request) => Promise.resolve(answers(request)));
  vi.stubGlobal("fetch", fetch);
  return fetch;
}

describe("ExportButton", () => {
  beforeEach(() => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
  });
  afterEach(() => {
    vi.useRealTimers();
  });

  it("requests the export, waits until it is ready and downloads it", async () => {
    let polls = 0;
    const fetch = stubApi((request) => {
      if (request.method === "POST") return Response.json(exported("queued"), { status: 202 });
      polls += 1;
      return Response.json(exported(polls < 2 ? "queued" : "ready"));
    });
    const navigate = vi.fn();
    render(withIntl(<ExportButton runId={RUN_ID} navigate={navigate} />));

    fireEvent.change(screen.getByRole("combobox", { name: ptBR["review.export.format"] }), {
      target: { value: "xlsx" },
    });
    fireEvent.click(screen.getByRole("button", { name: ptBR["review.export.action"] }));
    await vi.advanceTimersByTimeAsync(POLL_MS * 3);

    const posted = fetch.mock.calls[0]?.[0];
    expect(new URL(posted?.url ?? "").pathname).toBe(`/api/v1/forecast-runs/${RUN_ID}/exports`);
    expect(await posted?.clone().json()).toEqual({ kind: "forecast", format: "xlsx" });
    expect(navigate).toHaveBeenCalledWith(
      `${window.location.origin}/api/v1/exports/${EXPORT_ID}/download`,
    );
  });

  it("says when an XLSX is too large and suggests CSV", async () => {
    stubApi((request) =>
      request.method === "POST"
        ? Response.json(exported("queued"), { status: 202 })
        : Response.json(exported("failed", "export_too_large")),
    );
    const navigate = vi.fn();
    render(withIntl(<ExportButton runId={RUN_ID} navigate={navigate} />));

    fireEvent.click(screen.getByRole("button", { name: ptBR["review.export.action"] }));
    await vi.advanceTimersByTimeAsync(POLL_MS * 2);

    expect(await screen.findByText(ptBR["review.error.export_too_large"])).toBeInTheDocument();
    expect(navigate).not.toHaveBeenCalled();
  });

  it("finishes under StrictMode, whose trial unmount runs the effects twice", async () => {
    stubApi((request) =>
      Response.json(exported(request.method === "POST" ? "queued" : "ready"), {
        status: request.method === "POST" ? 202 : 200,
      }),
    );
    const navigate = vi.fn();
    render(
      <StrictMode>{withIntl(<ExportButton runId={RUN_ID} navigate={navigate} />)}</StrictMode>,
    );

    fireEvent.click(screen.getByRole("button", { name: ptBR["review.export.action"] }));
    await vi.advanceTimersByTimeAsync(POLL_MS * 2);

    expect(navigate).toHaveBeenCalledOnce();
    expect(await screen.findByRole("button", { name: ptBR["review.export.action"] })).toBeEnabled();
  });

  it("stops asking once the page is left", async () => {
    const fetch = stubApi((request) =>
      Response.json(exported("queued"), { status: request.method === "POST" ? 202 : 200 }),
    );
    const navigate = vi.fn();
    const { unmount } = render(withIntl(<ExportButton runId={RUN_ID} navigate={navigate} />));

    fireEvent.click(screen.getByRole("button", { name: ptBR["review.export.action"] }));
    await vi.advanceTimersByTimeAsync(POLL_MS);
    unmount();
    const asked = fetch.mock.calls.length;
    await vi.advanceTimersByTimeAsync(POLL_MS * 5);

    expect(fetch.mock.calls.length).toBe(asked);
    expect(navigate).not.toHaveBeenCalled();
  });

  it("gives up after its time limit and says to try later", async () => {
    stubApi((request) =>
      Response.json(exported("queued"), { status: request.method === "POST" ? 202 : 200 }),
    );
    const navigate = vi.fn();
    render(withIntl(<ExportButton runId={RUN_ID} navigate={navigate} />));

    fireEvent.click(screen.getByRole("button", { name: ptBR["review.export.action"] }));
    await vi.advanceTimersByTimeAsync(POLL_MS * (POLL_LIMIT + 1));

    expect(await screen.findByText(ptBR["review.error.export_timeout"])).toBeInTheDocument();
    expect(navigate).not.toHaveBeenCalled();
  });
});
