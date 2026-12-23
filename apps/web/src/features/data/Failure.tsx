import { useIntl } from "react-intl";

import { Button } from "../../design-system";
import { errorMessage } from "./messages";

/** Why something could not be read, and a way to read it again. */
export function Failure({ code, onRetry }: { code: string; onRetry: () => void }) {
  const intl = useIntl();
  return (
    <div className="flex flex-wrap items-center gap-3">
      <p role="alert">{intl.formatMessage({ id: errorMessage(code) })}</p>
      <Button size="sm" variant="secondary" onClick={onRetry}>
        {intl.formatMessage({ id: "data.browser.retry" })}
      </Button>
    </div>
  );
}
