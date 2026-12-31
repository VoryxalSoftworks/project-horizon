import { type ReactNode, useLayoutEffect, useRef, useState } from "react";
import { useIntl } from "react-intl";

import { Button } from "../design-system";
import type { MessageId } from "./messageId";

export interface ActionFormProps {
  /** Names the form. */
  label: string;
  action: string;
  danger?: boolean;
  /** The words of the button that closes it without sending; `common.close` without them. */
  closeLabel?: string;
  /** Why the API refused what was sent. */
  code?: string;
  /** The words for a problem code. */
  message: (code: string) => MessageId;
  children: ReactNode;
  /** Sends the form, unless something is missing. */
  onSubmit: () => Promise<void>;
  onClose: () => void;
}

/** A form, or a confirmation, for one action: it is sent once at a time, and can be closed without sending. Takes the
 * focus as it opens, which also brings it into view. */
export function ActionForm({
  label,
  action,
  danger = false,
  closeLabel,
  code,
  message,
  children,
  onSubmit,
  onClose,
}: ActionFormProps) {
  const intl = useIntl();
  const [sending, setSending] = useState(false);
  const form = useRef<HTMLFormElement>(null);
  useLayoutEffect(() => {
    form.current?.focus();
  }, []);
  return (
    <form
      ref={form}
      tabIndex={-1}
      aria-label={label}
      noValidate
      className="flex flex-col gap-4 focus:outline-none"
      onSubmit={(event) => {
        event.preventDefault();
        if (sending) return;
        setSending(true);
        void onSubmit().finally(() => {
          setSending(false);
        });
      }}
    >
      {children}
      {code !== undefined && (
        <p role="alert" className="text-sm font-medium text-danger">
          {intl.formatMessage({ id: message(code) })}
        </p>
      )}
      <div className="flex flex-wrap gap-3">
        <Button type="submit" variant={danger ? "danger" : "primary"} aria-disabled={sending}>
          {action}
        </Button>
        <Button variant="secondary" disabled={sending} onClick={onClose}>
          {closeLabel ?? intl.formatMessage({ id: "common.close" })}
        </Button>
      </div>
    </form>
  );
}
