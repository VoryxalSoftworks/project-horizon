/** Sending a file from the browser straight to the object store, with the link of an upload's ticket. */

import { ApiError } from "@horizon/web-kit/lib";

import type { Ticket } from "./api";

const CONTENT_TYPES: Record<string, string> = {
  csv: "text/csv",
  xlsx: "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
};

/** By the extension: a browser on Windows calls a `.csv` an Excel file. Undefined for a type the API refuses. */
export function contentTypeOf(filename: string): string | undefined {
  return CONTENT_TYPES[/\.([^.]+)$/.exec(filename)?.[1]?.toLowerCase() ?? ""];
}

/**
 * One PUT of the file to the ticket's link. `XMLHttpRequest`, since `fetch` reports no upload progress. It carries
 * the ticket's headers and never the caller's token: the link is the permission. The browser sets Content-Length
 * itself, from the file, and refuses a script that tries to.
 */
export function sendFile(
  ticket: Ticket,
  file: Blob,
  onProgress: (fraction: number) => void,
  signal: AbortSignal,
): Promise<void> {
  return new Promise((resolve, reject) => {
    const request = new XMLHttpRequest();
    const failed = () => {
      const expired = Date.now() >= new Date(ticket.expires_at).getTime();
      reject(new ApiError(expired ? "link_expired" : "not_sent"));
    };
    request.open("PUT", ticket.url);
    for (const [name, value] of Object.entries(ticket.headers))
      if (name.toLowerCase() !== "content-length") request.setRequestHeader(name, value);
    request.upload.onprogress = (event) => {
      if (event.lengthComputable && event.total > 0) onProgress(event.loaded / event.total);
    };
    request.onload = () => {
      if (request.status >= 200 && request.status < 300) resolve();
      else failed();
    };
    request.onerror = failed;
    request.onabort = () => {
      reject(new ApiError("cancelled"));
    };
    signal.addEventListener("abort", () => {
      request.abort();
    });
    request.send(file);
  });
}
