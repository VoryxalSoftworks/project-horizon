import { useRef, useState, type ReactNode } from "react";
import { useIntl } from "react-intl";
import { Button, Dialog } from "@horizon/web-kit/design-system";

import { supplierError } from "./messages";
import { codeOf } from "./requests";

export interface ConfirmProps {
  title: string;
  /** The words of the button that does it. */
  action: string;
  danger?: boolean;
  children: ReactNode;
  /** Does it. What it throws is shown, and the dialog stays. */
  onConfirm: () => Promise<void>;
  /** `isUnsure` after a failure: what the page shows may no longer hold. */
  onClose: (isUnsure: boolean) => void;
  /** Gives the focus back. */
  onReturnFocus: () => void;
}

/** Asks before something that cannot be undone. The focus starts on the button that leaves things as they are. */
export function Confirm({
  title,
  action,
  danger = false,
  children,
  onConfirm,
  onClose,
  onReturnFocus,
}: ConfirmProps) {
  const intl = useIntl();
  const [sending, setSending] = useState(false);
  const [code, setCode] = useState<string>();
  const keep = useRef<HTMLButtonElement>(null);
  const confirm = async () => {
    if (sending) return;
    setSending(true);
    setCode(undefined);
    try {
      await onConfirm();
    } catch (error) {
      setCode(codeOf(error));
    } finally {
      setSending(false);
    }
  };
  const close = () => {
    if (!sending) onClose(code !== undefined);
  };
  return (
    <Dialog
      open
      title={title}
      closeLabel={intl.formatMessage({ id: "common.close" })}
      initialFocus={keep}
      onReturnFocus={onReturnFocus}
      onOpenChange={close}
    >
      <div className="flex flex-col gap-4">
        {children}
        {code !== undefined && (
          <p role="alert" className="font-medium text-danger">
            {intl.formatMessage({ id: supplierError(code) })}
          </p>
        )}
        <div className="flex flex-wrap gap-3">
          <Button ref={keep} variant="secondary" aria-disabled={sending} onClick={close}>
            {intl.formatMessage({ id: "suppliers.keep" })}
          </Button>
          <Button
            variant={danger ? "danger" : "primary"}
            aria-disabled={sending}
            onClick={() => void confirm()}
          >
            {action}
          </Button>
        </div>
      </div>
    </Dialog>
  );
}
