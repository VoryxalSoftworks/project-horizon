/** The upload screens inside the app: what each user may open and do, and where each upload is. */
import { RouterProvider, createMemoryHistory } from "@tanstack/react-router";
import { act, cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { AuthProvider } from "../auth/AuthProvider";
import { Session } from "../auth/session";
import type { Batch, Upload } from "../features/data/api";
import {
  BATCH_ID,
  demand,
  grain,
  ingestedAs,
  report,
  row,
  upload,
  UPLOAD_ID,
} from "../features/data/fixtures";
import { LATE_MS } from "../features/data/UploadPage";
import { POLL_LIMIT, POLL_MS } from "../features/data/usePolled";
import { I18nProvider } from "../i18n/I18nProvider";
import { LOCALE_STORAGE_KEY } from "../i18n/locales";
import { axeViolations } from "../test/axe";
import { ptBR } from "../test/intl";
import { apiFor, meFixture } from "../test/me";
import { fakeProvider, type FakeProvider } from "../test/provider";
import { createAppRouter } from "./router";

const viewer = meFixture();
const writer = meFixture({ roles: ["planning-admin"], permissions: ["data.read", "data.ingest"] });
const PAGE = `/data/uploads/${UPLOAD_ID}`;

let provider: FakeProvider;
let session: Session;
let now: { upload: Upload; batch?: Batch };
let failure: string | undefined; // the code of the next answers for the upload

function open(path: string, me = writer) {
  provider.api = (request) => {
    const { pathname, searchParams } = new URL(request.url);
    if (pathname === "/api/v1/uploads")
      return Response.json(
        searchParams.has("cursor")
          ? { items: [{ ...upload, id: "2", filename: "antigo.csv" }], next_cursor: null }
          : { items: [now.upload], next_cursor: "next" },
      );
    if (pathname === `/api/v1/uploads/${UPLOAD_ID}` && failure !== undefined)
      return Response.json({ code: failure }, { status: 503 });
    if (pathname.startsWith(`/api/v1/uploads/${UPLOAD_ID}`)) return Response.json(now.upload);
    if (pathname === `/api/v1/batches/${BATCH_ID}/dq-report`)
      return now.batch?.status === "failed" // before the check
        ? Response.json({ code: "dq_report_not_found" }, { status: 404 })
        : Response.json(report);
    if (pathname === "/api/v1/data-readiness")
      return Response.json({ score: null, as_of: "2026-12-23", grains: [] });
    if (pathname === `/api/v1/batches/${BATCH_ID}`) return Response.json(now.batch);
    if (pathname === "/api/v1/datasets") return Response.json({ datasets: [demand] });
    return apiFor(me)(request);
  };
  const router = createAppRouter(createMemoryHistory({ initialEntries: [path] }));
  render(
    <I18nProvider>
      <AuthProvider session={session} devServer>
        <RouterProvider router={router} />
      </AuthProvider>
    </I18nProvider>,
  );
  return router;
}

const asked = (path: string) =>
  provider.apiRequests.filter((request) => new URL(request.url).pathname === path).length;

beforeEach(() => {
  localStorage.setItem(LOCALE_STORAGE_KEY, "pt-BR");
  provider = fakeProvider();
  session = new Session();
  now = { upload };
  failure = undefined;
});

afterEach(() => {
  vi.useRealTimers();
  cleanup();
  session.close();
  localStorage.clear();
});

describe("the list of uploads", () => {
  it("shows each upload's step and opens it, a page at a time", async () => {
    now = ingestedAs({ status: "quarantined" });
    const router = open("/data/uploads");

    expect(await screen.findByText(ptBR["data.status.quarantined"])).toBeInTheDocument();
    expect(screen.getByText(ptBR["data.dataset.demand_history"])).toBeInTheDocument();
    expect(await axeViolations()).toEqual([]);
    fireEvent.click(screen.getByRole("button", { name: ptBR["common.more"] }));
    expect(await screen.findByRole("link", { name: "antigo.csv" })).toBeInTheDocument();
    fireEvent.click(screen.getByRole("link", { name: "vendas.csv" }));
    expect(await screen.findByRole("heading", { name: "vendas.csv" })).toBeInTheDocument();
    expect(router.state.location.pathname).toBe(PAGE);
  });

  it("offers an upload only to who may make one", async () => {
    open("/data/uploads", viewer);
    await screen.findByRole("link", { name: "vendas.csv" });
    expect(screen.queryByRole("link", { name: ptBR["data.uploads.new"] })).not.toBeInTheDocument();
    cleanup();
    open("/data/uploads", writer);
    expect(await screen.findByRole("link", { name: ptBR["data.uploads.new"] })).toBeInTheDocument();
  });

  it("keeps the upload screen from who may not make one", async () => {
    open("/data/uploads/new", viewer);
    expect(
      await screen.findByRole("heading", { name: ptBR["access.denied.title"] }),
    ).toBeInTheDocument();
  });
});

describe("the data browser", () => {
  it("opens from the navigation to who may read data, and leads to the uploads", async () => {
    const router = open("/", viewer);
    fireEvent.click(await screen.findByRole("link", { name: ptBR["data.nav"] }));
    expect(
      await screen.findByRole("heading", { name: ptBR["data.browser.title"] }),
    ).toBeInTheDocument();
    fireEvent.click(await screen.findByRole("link", { name: ptBR["data.browser.uploads"] }));
    expect(await screen.findByRole("link", { name: "vendas.csv" })).toBeInTheDocument();
    expect(router.state.location.pathname).toBe("/data/uploads");
  });

  it("is not open to a user without the permission", async () => {
    open("/data", meFixture({ roles: ["another"], permissions: ["comments.write"] }));
    expect(
      await screen.findByRole("heading", { name: ptBR["access.denied.title"] }),
    ).toBeInTheDocument();
    expect(asked("/api/v1/data-readiness")).toBe(0);
  });
});

describe("an upload's page", () => {
  it("leads from a load to its data", async () => {
    const snapshot = grain();
    now = ingestedAs({ snapshot_id: snapshot.snapshot_id });
    const router = open(PAGE);
    const answer = provider.api;
    provider.api = (request) => {
      if (request.url.endsWith("/data-readiness"))
        return Response.json({ score: 82, as_of: "2026-12-23", grains: [snapshot] });
      return request.url.includes("/rows")
        ? Response.json({ items: [row("A-1")], next_cursor: null })
        : answer(request);
    };
    fireEvent.click(await screen.findByRole("link", { name: ptBR["data.report.browse"] }));
    expect(await screen.findByRole("cell", { name: "A-1" })).toBeInTheDocument();
    expect(screen.queryByText(ptBR["data.browser.notListed"])).not.toBeInTheDocument();
    expect(router.state.location.pathname).toBe("/data");
  });

  it("shows the quality report of a checked batch", async () => {
    now = ingestedAs({ status: "quarantined" });
    open(PAGE);
    expect(
      await screen.findByRole("region", { name: ptBR["data.report.title"] }),
    ).toBeInTheDocument();
  });

  it("opens at the mapping for who may ingest", async () => {
    open(PAGE);
    expect(await screen.findByLabelText(ptBR["data.mapping.dataset"])).toBeInTheDocument();
  });

  it("tells a viewer that the columns are not mapped, and offers no action", async () => {
    open(PAGE, viewer);
    expect(await screen.findByText(ptBR["data.upload.unmapped"])).toBeInTheDocument();
    expect(screen.queryByLabelText(ptBR["data.mapping.dataset"])).not.toBeInTheDocument();
    expect(asked("/api/v1/datasets")).toBe(0);
  });

  it("offers a viewer no check of a file that has not arrived", async () => {
    now = { upload: { ...upload, status: "awaiting_file", header: null } };
    open(PAGE, viewer);
    expect(await screen.findByText(ptBR["data.upload.waiting"])).toBeInTheDocument();
    expect(
      screen.queryByRole("button", { name: ptBR["data.upload.check"] }),
    ).not.toBeInTheDocument();
  });

  it("says why a file was refused", async () => {
    now = { upload: { ...upload, status: "rejected", rejection: "empty", header: null } };
    open(PAGE);
    expect(
      await screen.findByText(ptBR["data.rejection.empty"], { exact: false }),
    ).toBeInTheDocument();
  });

  it("follows the ingestion until it ends", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    now = ingestedAs({ status: "staging", rows: null });
    open(PAGE);
    expect(await screen.findByText(ptBR["data.status.staging"])).toBeInTheDocument();
    now = ingestedAs({ status: "committed" });
    await act(() => vi.advanceTimersByTimeAsync(POLL_MS + 50));

    expect(await screen.findByText(ptBR["data.status.committed"])).toBeInTheDocument();
    expect(screen.getByText("1.200 linhas")).toBeInTheDocument();
    const reads = asked(`/api/v1/batches/${BATCH_ID}`);
    await act(() => vi.advanceTimersByTimeAsync(POLL_MS * 5));
    expect(asked(`/api/v1/batches/${BATCH_ID}`)).toBe(reads); // settled: not read again
  });

  const wait = (ms: number) => act(() => vi.advanceTimersByTimeAsync(ms));
  const made = (ago: number) => new Date(Date.now() - ago).toISOString();

  it("keeps reading through a failure that may pass", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    now = ingestedAs({ status: "staging", created_at: made(0) });
    open(PAGE);
    await screen.findByText(ptBR["data.status.staging"]);
    failure = "identity_unavailable";
    await wait(POLL_MS + 50);
    expect(screen.getByRole("alert")).toHaveTextContent(ptBR["data.error.generic"]);
    failure = undefined;
    now = ingestedAs({ status: "committed" });
    await wait(POLL_MS + 50);

    expect(await screen.findByText(ptBR["data.status.committed"])).toBeInTheDocument();
    expect(screen.queryByRole("alert")).not.toBeInTheDocument();
  });

  it("stops at a final answer, and reads again on request", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    now = ingestedAs({ status: "staging", created_at: made(0) });
    open(PAGE);
    await screen.findByText(ptBR["data.status.staging"]);
    failure = "forbidden";
    await wait(POLL_MS + 50);
    const reads = asked(`/api/v1/uploads/${UPLOAD_ID}`);
    await wait(POLL_MS * 5);
    expect(asked(`/api/v1/uploads/${UPLOAD_ID}`)).toBe(reads);
    failure = undefined;
    fireEvent.click(screen.getByRole("button", { name: ptBR["data.upload.refresh"] }));
    await wait(50);
    expect(asked(`/api/v1/uploads/${UPLOAD_ID}`)).toBe(reads + 1);
  });

  it("stops reading what never settles", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    now = { upload: { ...upload, status: "awaiting_file", header: null } };
    open(PAGE, viewer);
    await screen.findByText(ptBR["data.upload.waiting"]);
    await wait(POLL_MS * (POLL_LIMIT + 5));
    expect(asked(`/api/v1/uploads/${UPLOAD_ID}`)).toBe(POLL_LIMIT);
    expect(screen.getByRole("button", { name: ptBR["data.upload.refresh"] })).toBeInTheDocument();
  });

  it("resumes a load that stopped, with the batch's own mapping, for who may ingest", async () => {
    now = ingestedAs({ status: "staging", created_at: made(LATE_MS + 1000) });
    open(PAGE, viewer);
    await screen.findByText(ptBR["data.status.staging"]);
    expect(
      screen.queryByRole("button", { name: ptBR["data.upload.resume"] }),
    ).not.toBeInTheDocument();
    cleanup();
    open(PAGE);
    fireEvent.click(await screen.findByRole("button", { name: ptBR["data.upload.resume"] }));
    await vi.waitFor(() => {
      expect(asked(`/api/v1/uploads/${UPLOAD_ID}:ingest`)).toBe(1);
    });
    const request = provider.apiRequests.find((one) => one.url.endsWith(":ingest"));
    expect(await request?.clone().json()).toEqual({
      dataset: "demand_history",
      mapping_id: now.batch?.mapping_id,
    });
  });

  it("waits for a complete hierarchy to load instead of calling it invalid", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    const last = { dataset: "hierarchy_leaves", waiting_for: [], created_at: made(0) };
    now = ingestedAs({ ...last, status: "validated" });
    open(PAGE);
    await screen.findByText(ptBR["data.status.validated"]);
    expect(screen.queryByText(ptBR["data.upload.treeInvalid"])).not.toBeInTheDocument();
    now = ingestedAs({ ...last, status: "committed" });
    await wait(POLL_MS + 50);
    expect(await screen.findByText(ptBR["data.status.committed"])).toBeInTheDocument();
  });

  it("says that a complete hierarchy that does not load may be invalid", async () => {
    now = ingestedAs({
      dataset: "hierarchy_leaves",
      status: "validated",
      created_at: made(LATE_MS + 1000),
    });
    open(PAGE);
    expect(await screen.findByText(ptBR["data.upload.treeInvalid"])).toBeInTheDocument();
  });

  it("lists what to fix, by column and line, without the file's values", async () => {
    now = ingestedAs({
      status: "failed",
      problems: [
        { rule: "type", column: "quantity", rows: 2, first_rows: [0, 7] },
        { rule: "file", reason: "too_many_rows" },
      ],
    });
    open(PAGE);
    expect(
      await screen.findByText(
        "Quantidade: 2 linhas têm um valor que não é do tipo esperado (linhas 2 e 9).",
      ),
    ).toBeInTheDocument();
    expect(screen.getByText(ptBR["data.upload.lines"])).toBeInTheDocument();
    expect(screen.getByText(ptBR["data.rejection.too_many_rows"])).toBeInTheDocument();
    expect(screen.getByText(ptBR["data.upload.again"])).toBeInTheDocument();
  });

  it("names the hierarchy files that are still missing", async () => {
    now = ingestedAs({
      dataset: "hierarchy_levels",
      status: "validated",
      waiting_for: ["hierarchy_nodes", "hierarchy_leaves"],
    });
    open(PAGE);
    expect(await screen.findByText(/Hierarquia: grupos e Hierarquia: membros/)).toBeInTheDocument();
  });

  it("says that an upload is not found", async () => {
    open(`/data/uploads/other`);
    provider.api = ((next) => (request: Request) =>
      request.url.endsWith("/uploads/other")
        ? Response.json({ code: "upload_not_found" }, { status: 404 })
        : next(request))(provider.api);
    expect(await screen.findByRole("alert")).toHaveTextContent(ptBR["data.error.upload_not_found"]);
  });
});
