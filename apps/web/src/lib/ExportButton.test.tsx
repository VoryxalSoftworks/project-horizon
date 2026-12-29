import { fireEvent, render, screen } from "@testing-library/react";
import { StrictMode } from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { requestExport } from "../features/forecasting/api";
import { RUN_ID } from "../features/forecasting/fixtures";
import { errorMessage } from "../features/forecasting/messages";
import { ptBR, withIntl } from "../test/intl";
import { ExportButton, POLL_LIMIT, POLL_MS } from "./ExportButton";
import type { Export } from "./exports";

const button = (
  <ExportButton
    request={(format) => requestExport(RUN_ID, format)}
    action={ptBR["review.export.action"]}
    message={errorMessage}
  />
);
const EXPORT_ID = "9a1b2c3d-0000-4000-8000-000000000151";

function exported(status: string, error_code: string | null = null): Export {
  return {
    id: EXPORT_ID,
    run_id: RUN_ID,
    plan_version_id: null,
    edits_seq: null,
    release_id: null,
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
  const fetch = vi.fn((request: Request) =>
    // The API answers 307 to the file, which `fetch` follows: what arrives is the file.
    Promise.resolve(request.url.endsWith("/download") ? new Response("a;b") : answers(request)),
  );
  vi.stubGlobal("fetch", fetch);
  return fetch;
}

/** Files the page saved: jsdom has neither object URLs nor downloads. */
let saved: { name: string; text: Promise<string> }[];

describe("ExportButton", () => {
  beforeEach(() => {
    saved = [];
    const blobs = new Map<string, Blob>();
    vi.spyOn(HTMLAnchorElement.prototype, "click").mockImplementation(function (
      this: HTMLAnchorElement,
    ) {
      saved.push({
        name: this.download,
        text: blobs.get(this.href)?.text() ?? Promise.resolve(""),
      });
    });
    URL.createObjectURL = (blob: Blob) => {
      const url = `blob:test/${String(blobs.size)}`;
      blobs.set(url, blob);
      return url;
    };
    URL.revokeObjectURL = vi.fn();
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
    render(withIntl(button));

    fireEvent.change(screen.getByRole("combobox", { name: ptBR["review.export.format"] }), {
      target: { value: "xlsx" },
    });
    fireEvent.click(screen.getByRole("button", { name: ptBR["review.export.action"] }));
    await vi.advanceTimersByTimeAsync(POLL_MS * 3);

    const posted = fetch.mock.calls[0]?.[0];
    expect(new URL(posted?.url ?? "").pathname).toBe(`/api/v1/forecast-runs/${RUN_ID}/exports`);
    expect(await posted?.clone().json()).toEqual({ kind: "forecast", format: "xlsx" });
    await vi.waitFor(() => {
      expect(saved).toHaveLength(1);
    });
    expect(saved[0]?.name).toBe(`forecast-${RUN_ID}.xlsx`);
    expect(await saved[0]?.text).toBe("a;b");
    expect(new URL(fetch.mock.calls.at(-1)?.[0].url ?? "").pathname).toBe(
      `/api/v1/exports/${EXPORT_ID}/download`,
    );
  });

  it("keeps the focus while the file is made, and asks for it once", async () => {
    const fetch = stubApi((request) =>
      Response.json(exported(request.method === "POST" ? "queued" : "ready"), {
        status: request.method === "POST" ? 202 : 200,
      }),
    );
    render(withIntl(button));
    const control = screen.getByRole("button", { name: ptBR["review.export.action"] });
    control.focus();
    fireEvent.click(control);
    expect(control).toHaveTextContent(ptBR["review.export.working"]);
    expect(control).toHaveAttribute("aria-disabled", "true");
    expect(control).toBeEnabled(); // a browser takes the focus from a disabled button
    fireEvent.click(control);
    await vi.advanceTimersByTimeAsync(POLL_MS * 2);
    await vi.waitFor(() => {
      expect(saved).toHaveLength(1);
    });
    expect(control).toHaveFocus();
    expect(fetch.mock.calls.filter(([request]) => request.method === "POST")).toHaveLength(1);
  });

  it("says when an XLSX is too large and suggests CSV", async () => {
    stubApi((request) =>
      request.method === "POST"
        ? Response.json(exported("queued"), { status: 202 })
        : Response.json(exported("failed", "export_too_large")),
    );
    render(withIntl(button));

    fireEvent.click(screen.getByRole("button", { name: ptBR["review.export.action"] }));
    await vi.advanceTimersByTimeAsync(POLL_MS * 2);

    expect(await screen.findByText(ptBR["review.error.export_too_large"])).toBeInTheDocument();
    expect(saved).toEqual([]);
  });

  it("finishes under StrictMode, whose trial unmount runs the effects twice", async () => {
    stubApi((request) =>
      Response.json(exported(request.method === "POST" ? "queued" : "ready"), {
        status: request.method === "POST" ? 202 : 200,
      }),
    );
    render(<StrictMode>{withIntl(button)}</StrictMode>);

    fireEvent.click(screen.getByRole("button", { name: ptBR["review.export.action"] }));
    await vi.advanceTimersByTimeAsync(POLL_MS * 2);

    await vi.waitFor(() => {
      expect(saved).toHaveLength(1);
    });
    expect(await screen.findByRole("button", { name: ptBR["review.export.action"] })).toBeEnabled();
  });

  it("says so when the file can't be fetched", async () => {
    vi.stubGlobal("fetch", (request: Request) =>
      request.url.endsWith("/download")
        ? Promise.reject(new TypeError("fetch failed"))
        : Promise.resolve(Response.json(exported("ready"))),
    );
    render(withIntl(button));
    fireEvent.click(screen.getByRole("button", { name: ptBR["review.export.action"] }));
    expect(await screen.findByText(ptBR["review.error.unreachable"])).toBeInTheDocument();
    expect(saved).toEqual([]);
  });

  it("stops asking once the page is left", async () => {
    const fetch = stubApi((request) =>
      Response.json(exported("queued"), { status: request.method === "POST" ? 202 : 200 }),
    );
    const { unmount } = render(withIntl(button));

    fireEvent.click(screen.getByRole("button", { name: ptBR["review.export.action"] }));
    await vi.advanceTimersByTimeAsync(POLL_MS);
    unmount();
    const asked = fetch.mock.calls.length;
    await vi.advanceTimersByTimeAsync(POLL_MS * 5);

    expect(fetch.mock.calls.length).toBe(asked);
    expect(saved).toEqual([]);
  });

  it("gives up after its time limit and says to try later", async () => {
    stubApi((request) =>
      Response.json(exported("queued"), { status: request.method === "POST" ? 202 : 200 }),
    );
    render(withIntl(button));

    fireEvent.click(screen.getByRole("button", { name: ptBR["review.export.action"] }));
    await vi.advanceTimersByTimeAsync(POLL_MS * (POLL_LIMIT + 1));

    expect(await screen.findByText(ptBR["review.error.export_timeout"])).toBeInTheDocument();
    expect(saved).toEqual([]);
  });
});
