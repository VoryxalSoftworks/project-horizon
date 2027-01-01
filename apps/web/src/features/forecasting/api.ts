/**
 * The forecast review's calls, through the client generated from `api/openapi.yaml`. Each returns
 * the body or throws an `ApiError` with the problem's `code`, so screens show a message per code.
 */
import type { components } from "@horizon/api-client-ts";

import { api } from "../../api/client";
import { body, type Page } from "../../lib/apiError";
import type { Export, ExportFormat } from "../../lib/exports";
import type { RunRequest } from "./newRun";

export type Data = components["schemas"]["GrainReadinessOut"];
export type Inventory = components["schemas"]["InventorySnapshotOut"];
export type Run = components["schemas"]["RunOut"];
export type RunReview = components["schemas"]["RunReviewOut"];
export type Series = components["schemas"]["RunSeriesOut"];
export type Chart = components["schemas"]["ChartOut"];

export function listRuns(cursor?: string): Promise<Page<Run>> {
  return body(api.GET("/v1/forecast-runs", { params: { query: { limit: 50, cursor } } }));
}

/** The newest data of each kind, the one loaded last first. */
export async function listData(): Promise<Data[]> {
  return (await body(api.GET("/v1/data-readiness"))).grains;
}

/** The versions of the stock balances, the newest first: as many as one request reads. */
export async function listInventory(): Promise<Inventory[]> {
  const query = { limit: 1000 };
  return (await body(api.GET("/v1/inventory-snapshots", { params: { query } }))).items;
}

/** The runs of a scope, to compare one with: as many as one request reads, the newest first. */
export async function runsOf(scope: string): Promise<Run[]> {
  const query = { scope, limit: 1000 };
  return (await body(api.GET("/v1/forecast-runs", { params: { query } }))).items;
}

/** Sent again with the same key, it starts one run. The API has the run only once a worker takes the request. */
export async function startRun(request: RunRequest, key: string): Promise<string> {
  const params = { header: { "Idempotency-Key": key } };
  return (await body(api.POST("/v1/forecast-runs", { params, body: request }))).id;
}

/** Asks the run to stop: it is `cancelled` a moment later. */
export async function cancelRun(runId: string): Promise<void> {
  await body(
    api.POST("/v1/forecast-runs/{run_id}:cancel", { params: { path: { run_id: runId } } }),
  );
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
