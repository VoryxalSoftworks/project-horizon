import { useEffect, useId, useRef } from "react";
import { useIntl } from "react-intl";

import { Button } from "../../design-system";
import { Failure } from "../../lib/Failure";
import { purchaseError } from "./messages";
import { maybeMade } from "./purchases";
import { useAutomatic, type AutomaticOutcome } from "./useAutomatic";

/** Whether purchase calculations start by themselves, and, for whoever decides on suggestions, the button that turns
 * that on or off. */
export function AutomaticCalculations({ canManage }: { canManage: boolean }) {
  const intl = useIntl();
  const { setting, outcome, sending, onTurn, onReadAgain } = useAutomatic();
  const title = useId();
  const about = useId();
  const heading = useRef<HTMLHeadingElement>(null);
  const unknown = outcome !== undefined && setting.kind === "failed";
  useEffect(() => {
    // The button that had the focus is gone with the state.
    if (unknown && document.activeElement === document.body) heading.current?.focus();
  }, [unknown]);

  return (
    <section aria-labelledby={title} className="flex flex-col items-start gap-2">
      <h2 ref={heading} id={title} tabIndex={-1} className="text-lg font-semibold">
        {intl.formatMessage({ id: "purchases.automatic.title" })}
      </h2>
      {setting.kind === "loading" && <p>{intl.formatMessage({ id: "common.loading" })}</p>}
      {setting.kind === "ready" && (
        <>
          <p>
            {intl.formatMessage({
              id: setting.value ? "purchases.automatic.on" : "purchases.automatic.off",
            })}
          </p>
          {canManage && (
            <>
              <p id={about} className="text-sm text-fg-muted">
                {intl.formatMessage({ id: "purchases.automatic.about" })}
              </p>
              <Button
                size="sm"
                variant="secondary"
                aria-describedby={about}
                aria-disabled={sending || undefined}
                onClick={() => {
                  void onTurn(!setting.value);
                }}
              >
                {intl.formatMessage({
                  id: setting.value
                    ? "purchases.automatic.turnOff"
                    : "purchases.automatic.turnOn",
                })}
              </Button>
            </>
          )}
        </>
      )}
      <div role="status" className="font-medium">
        {outcome !== undefined && <Said outcome={outcome} />}
      </div>
      {unknown && <p>{intl.formatMessage({ id: "purchases.automatic.notKnown" })}</p>}
      {setting.kind === "failed" && (
        <Failure
          code={setting.code}
          message={purchaseError}
          onRetry={() => {
            onReadAgain();
            heading.current?.focus(); // the button that asked for it goes
          }}
        />
      )}
    </section>
  );
}

function Said({ outcome }: { outcome: AutomaticOutcome }) {
  const intl = useIntl();
  if (outcome.kind === "changed")
    return intl.formatMessage({
      id: outcome.automatic ? "purchases.automatic.turnedOn" : "purchases.automatic.turnedOff",
    });
  return (
    <p className="text-danger">
      {maybeMade(outcome.code)
        ? intl.formatMessage({ id: "purchases.automatic.lost" })
        : intl.formatMessage(
            { id: "purchases.automatic.refused" },
            { reason: intl.formatMessage({ id: purchaseError(outcome.code) }) },
          )}
    </p>
  );
}
