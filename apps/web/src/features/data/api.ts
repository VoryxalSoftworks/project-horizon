/**
 * The data screens' calls, through the client generated from `api/openapi.yaml`. Each returns the body or throws an
 * `ApiError` with the problem's `code`, so screens show a message per code.
 */
import type { components } from "@horizon/api-client-ts";
import { ApiError, body, type Page } from "@horizon/web-kit/lib";

import { api } from "../../api/client";

export type Upload = components["schemas"]["UploadOut"];
export type Batch = components["schemas"]["BatchOut"];
export type Dataset = components["schemas"]["DatasetOut"];
export type DatasetColumn = components["schemas"]["DatasetColumnOut"];
export type Ticket = components["schemas"]["UploadTicketOut"];
export type SavedMapping = components["schemas"]["MappingOut"];
export type MappingBody = components["schemas"]["MappingIn"];

export type DqReport = components["schemas"]["DqReportOut"];
export type Finding = components["schemas"]["FindingOut"];
export type SeriesCounts = components["schemas"]["SeriesOut"];
export type GrainReadiness = components["schemas"]["GrainReadinessOut"];
export type DemandRow = components["schemas"]["DemandRowOut"];

export function getDqReport(batchId: string): Promise<DqReport> {
  return body(
    api.GET("/v1/batches/{batch_id}/dq-report", { params: { path: { batch_id: batchId } } }),
  );
}

export function listDqSeries(batchId: string, cursor?: string): Promise<Page<SeriesCounts>> {
  return body(
    api.GET("/v1/batches/{batch_id}/dq-report/series", {
      params: { path: { batch_id: batchId }, query: { limit: 25, cursor } },
    }),
  );
}

/** Each grain of the demand history, with its latest snapshot; the one committed last comes first. */
export async function listGrains(): Promise<GrainReadiness[]> {
  return (await body(api.GET("/v1/data-readiness"))).grains;
}

export function listRows(
  snapshotId: string,
  search: string,
  cursor?: string,
): Promise<Page<DemandRow>> {
  return body(
    api.GET("/v1/demand-snapshots/{snapshot_id}/rows", {
      params: {
        path: { snapshot_id: snapshotId },
        query: { limit: 50, cursor, search: search === "" ? undefined : search },
      },
    }),
  );
}

export function listUploads(cursor?: string): Promise<Page<Upload>> {
  return body(api.GET("/v1/uploads", { params: { query: { limit: 50, cursor } } }));
}

export function getUpload(uploadId: string): Promise<Upload> {
  return body(api.GET("/v1/uploads/{upload_id}", { params: { path: { upload_id: uploadId } } }));
}

export function getBatch(batchId: string): Promise<Batch> {
  return body(api.GET("/v1/batches/{batch_id}", { params: { path: { batch_id: batchId } } }));
}

export async function listDatasets(): Promise<Dataset[]> {
  return (await body(api.GET("/v1/datasets"))).datasets;
}

export function requestUpload(
  filename: string,
  contentType: string,
  size: number,
): Promise<Ticket> {
  return body(api.POST("/v1/uploads", { body: { filename, content_type: contentType, size } }));
}

/** Says the file is sent, so the API inspects it. Safe to repeat. */
export function completeUpload(uploadId: string): Promise<Upload> {
  return body(
    api.POST("/v1/uploads/{upload_id}:complete", { params: { path: { upload_id: uploadId } } }),
  );
}

/** The mapping saved for a file with the same columns, if there is one. */
export async function findMapping(
  uploadId: string,
  dataset: string,
): Promise<SavedMapping | undefined> {
  try {
    return await body(
      api.GET("/v1/uploads/{upload_id}/mappings/{dataset}", {
        params: { path: { upload_id: uploadId, dataset } },
      }),
    );
  } catch (error) {
    if (error instanceof ApiError && error.code === "mapping_not_found") return undefined;
    throw error;
  }
}

/** Goes on with a load that may have stopped without a result. One that still runs is not started twice. */
export function ingestAgain(batch: Batch): Promise<Batch> {
  return body(
    api.POST("/v1/uploads/{upload_id}:ingest", {
      params: { path: { upload_id: batch.upload_id } },
      body: { dataset: batch.dataset, mapping_id: batch.mapping_id },
    }),
  );
}

/** Saves the mapping and loads the file with it. */
export async function ingest(
  uploadId: string,
  dataset: string,
  mapping: MappingBody,
): Promise<Batch> {
  const saved = await body(
    api.PUT("/v1/uploads/{upload_id}/mappings/{dataset}", {
      params: { path: { upload_id: uploadId, dataset } },
      body: mapping,
    }),
  );
  return body(
    api.POST("/v1/uploads/{upload_id}:ingest", {
      params: { path: { upload_id: uploadId } },
      body: { dataset, mapping_id: saved.id },
    }),
  );
}
