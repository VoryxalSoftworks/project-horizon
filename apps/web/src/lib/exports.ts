/** The files that the API makes in the background: whether one is ready, and its download. A feature asks for its own. */
import type { components } from "@horizon/api-client-ts";

import { api } from "../api/client";
import { body } from "./apiError";

export type Export = components["schemas"]["ExportOut"];
export type ExportFormat = "csv" | "xlsx";

export function getExport(exportId: string): Promise<Export> {
  return body(api.GET("/v1/exports/{export_id}", { params: { path: { export_id: exportId } } }));
}

/**
 * Saves a ready export's file. Fetched, not opened as a link, which could not carry the caller's token: the API
 * answers 307 to a link that lasts 60 seconds, and the browser drops the token on the way to the object store.
 */
export async function downloadExport(made: Export): Promise<void> {
  const file = await body<Blob>(
    api.GET("/v1/exports/{export_id}/download", {
      params: { path: { export_id: made.id } },
      parseAs: "blob",
    }),
  );
  const url = URL.createObjectURL(file);
  const link = document.createElement("a");
  link.href = url;
  link.download = `${made.kind}-${made.release_id ?? made.run_id ?? made.id}.${made.format}`; // the file's name in the lake
  link.click();
  // Later: the browser may not have started reading it when `click` returns.
  setTimeout(() => {
    URL.revokeObjectURL(url);
  }, 60_000);
}
