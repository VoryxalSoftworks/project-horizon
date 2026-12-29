import { useEffect, useRef, useState } from "react";
import { useIntl } from "react-intl";

import { Button } from "../design-system";
import type { MessageId } from "../i18n/locales";
import { ApiError } from "./apiError";
import { downloadExport, getExport, type Export, type ExportFormat } from "./exports";

/** How often a queued export is asked about, and for how long. */
export const POLL_MS = 2000;
export const POLL_LIMIT = 150; // five minutes

type State = { kind: "idle" } | { kind: "working" } | { kind: "failed"; code: string };

export interface ExportButtonProps {
  /** Asks the API for the file. */
  request: (format: ExportFormat) => Promise<Export>;
  action: string;
  /** What the file is of, for who hears the button without what is around it, as where a list has several. */
  of?: string;
  /** The words for a problem code. */
  message: (code: string) => MessageId;
}

/** Makes a file as CSV or XLSX: request it, wait until it is ready, then download it. */
export function ExportButton({ request, action, of, message }: ExportButtonProps) {
  const intl = useIntl();
  const [format, setFormat] = useState<ExportFormat>("csv");
  const [state, setState] = useState<State>({ kind: "idle" });
  const alive = useRef(true);
  useEffect(() => {
    alive.current = true; // again after StrictMode's trial unmount
    return () => {
      alive.current = false;
    };
  }, []);

  async function start() {
    if (state.kind === "working") return;
    setState({ kind: "working" });
    try {
      let made = await request(format);
      for (let polls = 0; made.status === "queued"; polls += 1) {
        if (polls >= POLL_LIMIT) throw new ApiError("export_timeout");
        await new Promise((resolve) => setTimeout(resolve, POLL_MS));
        if (!alive.current) return;
        made = await getExport(made.id);
      }
      if (made.status !== "ready") throw new ApiError(made.error_code ?? "export_failed");
      await downloadExport(made);
      if (alive.current) setState({ kind: "idle" });
    } catch (error) {
      if (alive.current)
        setState({ kind: "failed", code: error instanceof ApiError ? error.code : "unexpected" });
    }
  }

  const formatLabel = intl.formatMessage({ id: "review.export.format" });
  const label =
    state.kind === "working" ? intl.formatMessage({ id: "review.export.working" }) : action;
  return (
    <div className="flex flex-wrap items-center gap-2">
      <label className="flex items-center gap-2 text-sm">
        {formatLabel}
        <select
          aria-label={of === undefined ? undefined : `${formatLabel}: ${of}`}
          className="h-8 rounded border border-line bg-surface px-2"
          value={format}
          onChange={(event) => {
            setFormat(event.target.value === "xlsx" ? "xlsx" : "csv");
          }}
        >
          <option value="csv">CSV</option>
          <option value="xlsx">XLSX</option>
        </select>
      </label>
      <Button
        size="sm"
        aria-label={of === undefined ? undefined : `${label}: ${of}`}
        onClick={() => void start()}
        className="aria-disabled:opacity-50"
        aria-disabled={state.kind === "working"} // and not disabled, which would lose the focus
      >
        {label}
      </Button>
      <p role="status" className="text-sm text-danger">
        {state.kind === "failed" && intl.formatMessage({ id: message(state.code) })}
      </p>
    </div>
  );
}
