/**
 * The forecast review's calls, through the client generated from `api/openapi.yaml`. Each returns
 * the body or throws an `ApiError` with the problem's `code`, so screens show a message per code.
 */
import type { components } from "@horizon/api-client-ts";

import { API_BASE, api } from "../../api/client";

export type Run = components["schemas"]["RunOut"];
export type RunReview = components["schemas"]["RunReviewOut"];
export type Series = components["schemas"]["RunSeriesOut"];
export type Chart = components["schemas"]["ChartOut"];
export type Export = components["schemas"]["ExportOut"];
export type ExportFormat = "csv" | "xlsx";

export interface Page<T> {
  items: T[];
  next_cursor: string | null;
}

/** An answer of the API that is not a success: its problem `code`, or `unreachable`. */
export class ApiError extends Error {
  constructor(readonly code: string) {
    super(code);
    this.name = "ApiError";
  }
}

async function body<T>(call: Promise<{ data?: T; error?: unknown }>): Promise<T> {
  let answer: { data?: T; error?: unknown };
  try {
    answer = await call;
  } catch {
    throw new ApiError("unreachable");
  }
  if (answer.data === undefined) {
    const problem = answer.error as { code?: unknown } | undefined;
    throw new ApiError(typeof problem?.code === "string" ? problem.code : "unexpected");
  }
  return answer.data;
}

export function listRuns(cursor?: string): Promise<Page<Run>> {
  return body(api.GET("/v1/forecast-runs", { params: { query: { limit: 50, cursor } } }));
}

export function getRun(runId: string): Promise<RunReview> {
  return body(api.GET("/v1/forecast-runs/{run_id}", { params: { path: { run_id: runId } } }));
}

export function listSeries(runId: string, search?: string, cursor?: string): Promise<Page<Series>> {
  return body(
    api.GET("/v1/forecast-runs/{run_id}/series", {
      params: {
        path: { run_id: runId },
        query: { limit: 50, cursor, search: search || undefined },
      },
    }),
  );
}

export function getChart(runId: string, seriesId: string): Promise<Chart> {
  return body(
    api.GET("/v1/forecast-runs/{run_id}/series/{series_id}", {
      params: { path: { run_id: runId, series_id: seriesId } },
    }),
  );
}

export function requestExport(runId: string, format: ExportFormat): Promise<Export> {
  return body(
    api.POST("/v1/forecast-runs/{run_id}/exports", {
      params: { path: { run_id: runId } },
      body: { kind: "forecast", format },
    }),
  );
}

export function getExport(exportId: string): Promise<Export> {
  return body(api.GET("/v1/exports/{export_id}", { params: { path: { export_id: exportId } } }));
}

/** Where the browser downloads a ready export: the API answers 307 to a link that lasts 60 seconds. */
// The browser opens it itself and follows its redirect to storage, so it carries no Authorization header: it works
// with the local development identity; the signed-in web app (#85) needs a way to send its caller.
export function downloadUrl(exportId: string): string {
  return `${API_BASE}/v1/exports/${encodeURIComponent(exportId)}/download`;
}
