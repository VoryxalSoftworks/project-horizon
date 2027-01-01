import { useState } from "react";
import { useIntl } from "react-intl";
import { Button } from "@horizon/web-kit/design-system";
import { ApiError, useFormat } from "@horizon/web-kit/lib";

import { usePortal } from "../../auth/SignIn";
import { errorText } from "../../i18n/locales";
import { acceptInvitation, type Customer } from "./api";

/** An invitation that waits for an answer. */
export function Invitation({
  customer,
  onAccepted,
}: {
  customer: Customer;
  onAccepted: () => void;
}) {
  const intl = useIntl();
  const { date } = useFormat();
  const { api } = usePortal();
  const [busy, setBusy] = useState(false);
  const [code, setCode] = useState<string>();

  const accept = () => {
    if (busy) return;
    setBusy(true);
    setCode(undefined);
    acceptInvitation(api, customer.tenant_id).then(onAccepted, (error: unknown) => {
      setBusy(false);
      setCode(error instanceof ApiError ? error.code : "unexpected");
    });
  };

  return (
    <div className="flex flex-col items-start gap-3">
      <p>
        {intl.formatMessage(
          { id: "invitation.body" },
          {
            customer: customer.customer,
            supplier: customer.supplier,
            day: date(new Date(customer.answer_by)),
          },
        )}
      </p>
      <p className="text-fg-muted">{intl.formatMessage({ id: "invitation.seen" })}</p>
      {/* It stays pressable for the eye and the keyboard: a button that is disabled loses the focus. */}
      <Button aria-disabled={busy} onClick={accept}>
        {intl.formatMessage(
          { id: busy ? "common.loading" : "invitation.accept" },
          { customer: customer.customer },
        )}
      </Button>
      {code !== undefined && <p role="alert">{intl.formatMessage({ id: errorText(code) })}</p>}
    </div>
  );
}
