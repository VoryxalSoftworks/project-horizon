import { useIntl } from "react-intl";

import { Button } from "../design-system";
import type { MessageId } from "../i18n/locales";

export interface FailureProps {
  code: string;
  /** The words for a problem code. */
  message: (code: string) => MessageId;
  onRetry: () => void;
}

/** Why something could not be read, and a way to read it again. */
export function Failure({ code, message, onRetry }: FailureProps) {
  const intl = useIntl();
  return (
    <div className="flex flex-wrap items-center gap-3">
      <p role="alert">{intl.formatMessage({ id: message(code) })}</p>
      <Button size="sm" variant="secondary" onClick={onRetry}>
        {intl.formatMessage({ id: "common.retry" })}
      </Button>
    </div>
  );
}
