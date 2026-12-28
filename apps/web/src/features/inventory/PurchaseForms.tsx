/** The dialogs of the purchases: why some are rejected, another quantity, and a release, which is for good. */
import { useRef, useState, type ReactNode, type RefObject } from "react";
import { useIntl } from "react-intl";

import { Button, Dialog, TextField } from "../../design-system";
import type { MessageId } from "../../i18n/locales";
import { useFormat } from "../../lib/format";
import { readNumber } from "../../lib/readNumber";
import { SelectField } from "../../lib/SelectField";
import { purchaseError, reasonName, unitsOf } from "./messages";
import { maybeMade, type Reason, type Suggestion } from "./purchases";

const REASONS = Object.keys({
  enough_stock: 0,
  already_ordered: 0,
  demand_too_high: 0,
  supplier_unavailable: 0,
  item_ending: 0,
  budget: 0,
  other: 0,
} satisfies Record<Reason, 0>) as Reason[];

interface FormProps {
  onClose: () => void;
  /** Gives the focus back. */
  onReturnFocus: () => void;
}

interface FrameProps extends FormProps {
  title: string;
  description?: string;
  action: string;
  danger?: boolean;
  initialFocus?: RefObject<HTMLElement | null>;
  /** Sends it, unless something is missing. Answers with a problem code when it was not made, or may not have been. */
  onSend: () => Promise<string | undefined> | undefined;
  /** The words for a code where they differ from those of the lists. */
  explain?: (code: string) => MessageId | undefined;
  children?: ReactNode;
}

/** Closes once what it sent has an outcome, which the page shows. */
function FormDialog({
  title,
  description,
  action,
  danger = false,
  initialFocus,
  onSend,
  explain,
  onClose,
  onReturnFocus,
  children,
}: FrameProps) {
  const intl = useIntl();
  const [code, setCode] = useState<string>();
  const [sending, setSending] = useState(false);
  const send = async () => {
    const sent = sending ? undefined : onSend();
    if (sent === undefined) return;
    setSending(true);
    setCode(undefined);
    const refused = await sent;
    setSending(false);
    if (refused === undefined) onClose();
    else setCode(refused);
  };
  return (
    <Dialog
      open
      title={title}
      description={description}
      closeLabel={intl.formatMessage({ id: "common.close" })}
      initialFocus={initialFocus}
      onReturnFocus={onReturnFocus}
      onOpenChange={(open) => {
        if (!open && !sending) onClose();
      }}
    >
      <form
        noValidate
        className="mt-4 flex flex-col gap-4"
        onSubmit={(event) => {
          event.preventDefault();
          void send();
        }}
      >
        {children}
        {code !== undefined && (
          <p role="alert" className="text-sm font-medium text-danger">
            {intl.formatMessage({ id: explain?.(code) ?? purchaseError(code) })}
          </p>
        )}
        <div>
          <Button type="submit" variant={danger ? "danger" : "primary"} aria-disabled={sending}>
            {intl.formatMessage({ id: "purchases.confirm" }, { action })}
          </Button>
        </div>
      </form>
    </Dialog>
  );
}

export interface RejectDialogProps extends FormProps {
  count: number;
  onReject: (reason: Reason) => Promise<string | undefined>;
}

export function RejectDialog({ count, onReject, ...frame }: RejectDialogProps) {
  const intl = useIntl();
  const [reason, setReason] = useState<Reason>();
  const [missing, setMissing] = useState(false);
  return (
    <FormDialog
      {...frame}
      title={intl.formatMessage({ id: "purchases.reject.title" }, { count })}
      action={intl.formatMessage({ id: "purchases.reject" })}
      explain={lostDecision}
      onSend={() => {
        setMissing(reason === undefined);
        return reason === undefined ? undefined : onReject(reason);
      }}
    >
      <SelectField
        label={intl.formatMessage({ id: "purchases.reason" })}
        value={reason ?? ""}
        error={missing ? intl.formatMessage({ id: "purchases.reason.missing" }) : undefined}
        onChange={(value) => {
          setMissing(false);
          setReason(REASONS.find((one) => one === value));
        }}
      >
        <option value="">{intl.formatMessage({ id: "inventory.choose" })}</option>
        {REASONS.map((one) => (
          <option key={one} value={one}>
            {reasonName(intl, one)}
          </option>
        ))}
      </SelectField>
    </FormDialog>
  );
}

/** Nobody knows whether a decision was made. Sent again, it is found out. */
export function lostDecision(code: string): MessageId | undefined {
  return maybeMade(code) ? "purchases.lost" : undefined;
}

export interface QuantityDialogProps extends FormProps {
  of: Suggestion;
  onChange: (quantity: number) => Promise<string | undefined>;
}

export function QuantityDialog({ of, onChange, ...frame }: QuantityDialogProps) {
  const intl = useIntl();
  const format = useFormat();
  const field = useRef<HTMLInputElement>(null);
  const [text, setText] = useState(() =>
    format.number(of.quantity, { maximumFractionDigits: 6, useGrouping: false }),
  );
  const [wrong, setWrong] = useState(false);
  return (
    <FormDialog
      {...frame}
      title={intl.formatMessage({ id: "purchases.quantity.title" })}
      description={intl.formatMessage(
        { id: "purchases.of" },
        { item: of.item_code, location: of.location_code },
      )}
      action={intl.formatMessage({ id: "purchases.quantity.save" })}
      explain={lostDecision}
      initialFocus={field}
      onSend={() => {
        const quantity = readNumber(text, intl.formatNumberToParts(12345.6));
        const missing = quantity === undefined || quantity === 0;
        setWrong(missing);
        if (missing) field.current?.focus();
        return missing ? undefined : onChange(quantity);
      }}
    >
      <TextField
        ref={field}
        label={intl.formatMessage({ id: "purchases.column.quantity" })}
        hint={intl.formatMessage(
          { id: "purchases.quantity.hint" },
          {
            suggested: unitsOf(format, of.suggested_quantity),
            minimum:
              of.minimum_order_quantity === null
                ? "none"
                : unitsOf(format, of.minimum_order_quantity),
            lot: of.lot_multiple === null ? "none" : unitsOf(format, of.lot_multiple),
          },
        )}
        error={wrong ? intl.formatMessage({ id: "purchases.quantity.wrong" }) : undefined}
        inputMode="decimal"
        autoComplete="off"
        value={text}
        onChange={(event) => {
          setText(event.target.value);
        }}
      />
    </FormDialog>
  );
}

export interface ReleaseDialogProps extends FormProps {
  /** How many were chosen; undefined for all that are accepted. */
  count?: number;
  onRelease: (key: string) => Promise<string | undefined>;
}

export function ReleaseDialog({ count, onRelease, ...frame }: ReleaseDialogProps) {
  const intl = useIntl();
  const [key] = useState(() => crypto.randomUUID()); // of this release, however many times it is sent
  return (
    <FormDialog
      {...frame}
      title={intl.formatMessage({ id: "purchases.release.title" })}
      description={intl.formatMessage(
        { id: count === undefined ? "purchases.release.aboutAll" : "purchases.release.about" },
        { count },
      )}
      action={intl.formatMessage({
        id: count === undefined ? "purchases.releaseAll" : "purchases.release",
      })}
      danger
      explain={(code) => (maybeMade(code) ? "purchases.release.lost" : undefined)}
      onSend={() => onRelease(key)}
    />
  );
}
