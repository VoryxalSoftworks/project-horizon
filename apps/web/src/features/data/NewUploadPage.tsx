import { useEffect, useId, useRef, useState } from "react";
import { useIntl } from "react-intl";
import { ApiError } from "@horizon/web-kit/lib";
import { Button, Card, cx, focusRing } from "@horizon/web-kit/design-system";

import { completeUpload, requestUpload } from "./api";
import { errorMessage } from "./messages";
import { contentTypeOf, sendFile } from "./upload";

type State =
  | { kind: "choosing"; code?: string }
  | { kind: "sending"; fraction: number }
  /** The object store has the file. When telling the API fails, only that is tried again. */
  | { kind: "sent"; uploadId: string; code?: string };

/** Sends one file: a link for exactly that file, the file straight to the object store, then its inspection. */
export function NewUploadPage({ onSent }: { onSent: (uploadId: string) => void }) {
  const intl = useIntl();
  const fieldId = useId();
  const [file, setFile] = useState<File>();
  const [state, setState] = useState<State>({ kind: "choosing" });
  const sending = useRef<AbortController>(undefined);
  useEffect(
    () => () => {
      sending.current?.abort(); // leaving the page stops the upload
    },
    [],
  );

  async function finish(uploadId: string, signal: AbortSignal) {
    setState({ kind: "sent", uploadId });
    try {
      await completeUpload(uploadId);
      if (!signal.aborted) onSent(uploadId);
    } catch (error) {
      const code = error instanceof ApiError ? error.code : "unexpected";
      if (!signal.aborted) setState({ kind: "sent", uploadId, code });
    }
  }

  async function start(chosen: File) {
    const contentType = contentTypeOf(chosen.name);
    if (contentType === undefined || chosen.size === 0) {
      setState({ kind: "choosing", code: chosen.size === 0 ? "empty_file" : "unsupported_type" });
      return;
    }
    const controller = new AbortController();
    sending.current = controller;
    setState({ kind: "sending", fraction: 0 });
    try {
      const ticket = await requestUpload(chosen.name, contentType, chosen.size);
      controller.signal.throwIfAborted();
      const report = (fraction: number) => {
        if (!controller.signal.aborted) setState({ kind: "sending", fraction });
      };
      await sendFile(ticket, chosen, report, controller.signal);
      await finish(ticket.upload_id, controller.signal);
    } catch (error) {
      if (controller.signal.aborted) return;
      setState({ kind: "choosing", code: error instanceof ApiError ? error.code : "unexpected" });
    }
  }

  const code = state.kind === "sending" ? undefined : state.code;
  return (
    <div className="flex max-w-3xl flex-col gap-4">
      <h1 className="text-2xl font-semibold">{intl.formatMessage({ id: "data.new.title" })}</h1>
      <Card>
        <form
          className="flex flex-col gap-4"
          onSubmit={(event) => {
            event.preventDefault();
            if (file !== undefined) void start(file);
          }}
        >
          <p className="text-sm">{intl.formatMessage({ id: "data.new.intro" })}</p>
          <div className="flex flex-col gap-1">
            <label htmlFor={fieldId} className="text-sm font-medium">
              {intl.formatMessage({ id: "data.new.file" })}
            </label>
            <input
              id={fieldId}
              type="file"
              accept=".csv,.xlsx"
              disabled={state.kind !== "choosing"}
              className={cx("text-sm", focusRing)}
              onChange={(event) => {
                setFile(event.target.files?.[0]);
                setState({ kind: "choosing" });
              }}
            />
          </div>
          {state.kind === "choosing" && (
            <Button type="submit" className="self-start" disabled={file === undefined}>
              {intl.formatMessage({ id: "data.new.action" })}
            </Button>
          )}
          {state.kind === "sending" && (
            <div className="flex flex-col items-start gap-2">
              <progress
                className="w-full accent-accent"
                max={1}
                value={state.fraction}
                aria-label={intl.formatMessage({ id: "data.new.progress" })}
              />
              <p className="text-sm">
                {intl.formatMessage(
                  { id: "data.new.sent" },
                  { percent: intl.formatNumber(state.fraction, { style: "percent" }) },
                )}
              </p>
              <Button
                variant="secondary"
                onClick={() => {
                  sending.current?.abort();
                  setState({ kind: "choosing" });
                }}
              >
                {intl.formatMessage({ id: "data.new.cancel" })}
              </Button>
            </div>
          )}
          {state.kind === "sent" && state.code === undefined && (
            <p role="status">{intl.formatMessage({ id: "data.new.finishing" })}</p>
          )}
          {code !== undefined && (
            <p role="alert" className="text-sm font-medium text-danger">
              {intl.formatMessage({ id: errorMessage(code) })}
            </p>
          )}
          {state.kind === "sent" && state.code !== undefined && (
            <Button
              className="self-start"
              onClick={() => {
                const controller = new AbortController();
                sending.current = controller;
                void finish(state.uploadId, controller.signal);
              }}
            >
              {intl.formatMessage({ id: "data.new.retry" })}
            </Button>
          )}
        </form>
      </Card>
    </div>
  );
}
