import { useEffect, useRef, useState } from "react";
import { useIntl } from "react-intl";

import { Button } from "../../design-system";
import { ApiError, downloadUrl, getExport, requestExport, type ExportFormat } from "./api";
import { errorMessage } from "./messages";

/** How often a queued export is asked about, and for how long. */
export const POLL_MS = 2000;
export const POLL_LIMIT = 150; // five minutes

type State = { kind: "idle" } | { kind: "working" } | { kind: "failed"; code: string };

/** Exports the run's forecast as CSV or XLSX: request it, wait until it is ready, then download it. */
export function ExportButton({
  runId,
  navigate = (url) => {
    window.location.assign(url);
  },
}: {
  runId: string;
  navigate?: (url: string) => void;
}) {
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
    setState({ kind: "working" });
    try {
      let made = await requestExport(runId, format);
      for (let polls = 0; made.status === "queued"; polls += 1) {
        if (polls >= POLL_LIMIT) throw new ApiError("export_timeout");
        await new Promise((resolve) => setTimeout(resolve, POLL_MS));
        if (!alive.current) return;
        made = await getExport(made.id);
      }
      if (made.status !== "ready") throw new ApiError(made.error_code ?? "export_failed");
      navigate(downloadUrl(made.id));
      setState({ kind: "idle" });
    } catch (error) {
      if (alive.current)
        setState({ kind: "failed", code: error instanceof ApiError ? error.code : "unexpected" });
    }
  }

  return (
    <div className="flex flex-wrap items-center gap-2">
      <label className="flex items-center gap-2 text-sm">
        {intl.formatMessage({ id: "review.export.format" })}
        <select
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
      <Button size="sm" onClick={() => void start()} disabled={state.kind === "working"}>
        {intl.formatMessage({
          id: state.kind === "working" ? "review.export.working" : "review.export.action",
        })}
      </Button>
      <p role="status" className="text-sm text-danger">
        {state.kind === "failed" && intl.formatMessage({ id: errorMessage(state.code) })}
      </p>
    </div>
  );
}
