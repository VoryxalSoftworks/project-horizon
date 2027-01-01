import { useIntl } from "react-intl";
import { PeriodRange } from "@horizon/web-kit/forecast";

import { useAccount } from "../../auth/AuthProvider";
import type { Copy } from "./api";
import { Confirm } from "./Confirm";
import { codeOf, send } from "./requests";

const CODES = 10; // of the items that it names

export interface ToSend {
  copy: Copy;
  supplierName: string;
  /** How many items the supplier will see. */
  items: number;
  /** Their codes, where the page has them. */
  itemCodes?: readonly string[];
}

interface SendDialogProps {
  chosen: readonly ToSend[];
  onSent: () => void;
  /** The API would not send them, since one is out of date. */
  onOutdated: () => void;
  /** `isUnsure` after a failure: some may have been sent. */
  onClose: (isUnsure: boolean) => void;
  onReturnFocus: () => void;
}

/** The last question before suppliers read a forecast: who gets what, and that it cannot be taken back. */
export function SendDialog({
  chosen,
  onSent,
  onOutdated,
  onClose,
  onReturnFocus,
}: SendDialogProps) {
  const intl = useIntl();
  const { me } = useAccount();
  const count = chosen.length;
  return (
    <Confirm
      title={intl.formatMessage({ id: "suppliers.send.ask" }, { count })}
      action={intl.formatMessage({ id: "suppliers.send.do" }, { count })}
      onConfirm={async () => {
        try {
          await send(
            chosen.map(({ copy }) => copy.id),
            me.user_id,
          );
        } catch (error) {
          if (codeOf(error) !== "supplier_copy_outdated") throw error;
          onOutdated();
          return;
        }
        onSent();
      }}
      onClose={onClose}
      onReturnFocus={onReturnFocus}
    >
      <ul
        aria-label={intl.formatMessage({ id: "suppliers.send.what" })}
        // A long list scrolls by keyboard.
        tabIndex={count > 1 ? 0 : undefined}
        className="flex max-h-72 flex-col gap-3 overflow-auto"
      >
        {chosen.map(({ copy, supplierName, items, itemCodes }) => (
          <li key={copy.id}>
            <p className="font-medium wrap-anywhere">{supplierName}</p>
            <p className="wrap-anywhere">
              {intl.formatMessage(
                { id: "suppliers.send.line" },
                { name: copy.name, items, periods: copy.periods?.length ?? 0 },
              )}
              {": "}
              {copy.until !== null && <PeriodRange from={copy.periods?.[0]} until={copy.until} />}
            </p>
            {copy.by_location && <p>{intl.formatMessage({ id: "suppliers.send.byLocation" })}</p>}
            {itemCodes !== undefined && (
              <p className="text-fg-muted wrap-anywhere">
                {intl.formatMessage(
                  { id: "suppliers.send.items" },
                  {
                    codes: itemCodes.slice(0, CODES).join(", "),
                    more: Math.max(0, itemCodes.length - CODES),
                  },
                )}
              </p>
            )}
          </li>
        ))}
      </ul>
      <p className="font-medium">{intl.formatMessage({ id: "suppliers.send.forGood" })}</p>
    </Confirm>
  );
}
