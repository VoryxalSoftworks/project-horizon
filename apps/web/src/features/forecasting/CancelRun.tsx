/** To cancel a forecast: the button, the dialog that asks first, and what came of it. */
import { useRef, useState } from "react";
import { useIntl } from "react-intl";
import { Button, Dialog } from "@horizon/web-kit/design-system";
import { ApiError } from "@horizon/web-kit/lib";

import type { MessageId } from "../../i18n/locales";
import { cancelRun, type Run } from "./api";
import { errorMessage } from "./messages";

/** What the API answered: it asked the forecast to stop, or there was nothing left to stop. */
export type Cancelled = "asked" | "ended";

interface CancelRunProps {
  runId: string;
  /** The run as last read; none while no worker has registered it. */
  run?: Run;
  /** What an earlier cancellation here led to. */
  outcome?: Cancelled;
  onCancelled: (outcome: Cancelled) => void;
}

/** What to say after a cancellation: the run itself decides, once it ended. */
function resultMessage(outcome: Cancelled, run: Run | undefined): MessageId | undefined {
  if (run?.status === "completed") return "forecast.cancel.completed";
  if (run?.status === "cancelled") return "forecast.cancel.done";
  if (run?.status === "failed") return undefined; // the page says why
  if (outcome === "ended") return "forecast.cancel.ended";
  return run === undefined ? "forecast.cancel.askedBeforeStart" : "forecast.cancel.asked";
}

/** For a run that has not ended, to who may start one. */
export function CancelRun({ runId, run, outcome, onCancelled }: CancelRunProps) {
  const intl = useIntl();
  const [open, setOpen] = useState(false);
  const [sending, setSending] = useState(false);
  const [code, setCode] = useState<string>();
  const keep = useRef<HTMLButtonElement>(null);
  const button = useRef<HTMLButtonElement>(null);
  const result = useRef<HTMLParagraphElement>(null);

  const isOffered = outcome === undefined && (run === undefined || run.status === "running");
  const said = outcome === undefined ? undefined : resultMessage(outcome, run);

  const send = async () => {
    setSending(true);
    setCode(undefined);
    let answer: Cancelled = "asked";
    try {
      await cancelRun(runId);
    } catch (error) {
      const refused = error instanceof ApiError ? error.code : "unexpected";
      if (refused !== "run_not_running") {
        setCode(refused);
        setSending(false);
        return;
      }
      answer = "ended";
    }
    setSending(false);
    setOpen(false);
    onCancelled(answer);
  };
  const close = () => {
    if (!sending) setOpen(false);
  };

  return (
    <>
      {isOffered && (
        <Button
          ref={button}
          variant="secondary"
          className="self-start"
          onClick={() => {
            setCode(undefined);
            setOpen(true);
          }}
        >
          {intl.formatMessage({ id: "forecast.cancel" })}
        </Button>
      )}
      {said !== undefined && (
        <p ref={result} role="status" tabIndex={-1} className="focus:outline-none">
          {intl.formatMessage({ id: said })}
        </p>
      )}
      <Dialog
        open={open}
        title={intl.formatMessage({ id: "forecast.cancel.ask" })}
        description={intl.formatMessage({ id: "forecast.cancel.forGood" })}
        closeLabel={intl.formatMessage({ id: "common.close" })}
        initialFocus={keep}
        onReturnFocus={() => {
          // A run that failed meanwhile leaves neither: the page itself then.
          (button.current ?? result.current ?? document.querySelector("main"))?.focus();
        }}
        onOpenChange={close}
      >
        <div className="flex flex-col gap-4">
          {code !== undefined && (
            <p role="alert" className="font-medium text-danger">
              {intl.formatMessage({
                id:
                  code === "workflows_unavailable"
                    ? "forecast.cancel.unavailable"
                    : errorMessage(code),
              })}
            </p>
          )}
          <div className="flex flex-wrap gap-3">
            <Button ref={keep} variant="secondary" aria-disabled={sending} onClick={close}>
              {intl.formatMessage({ id: "forecast.cancel.keep" })}
            </Button>
            <Button
              variant="danger"
              aria-disabled={sending}
              onClick={() => {
                if (!sending) void send();
              }}
            >
              {intl.formatMessage({ id: "forecast.cancel" })}
            </Button>
          </div>
        </div>
      </Dialog>
    </>
  );
}
