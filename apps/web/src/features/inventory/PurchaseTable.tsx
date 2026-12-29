import { Fragment, useEffect, useRef, useState } from "react";
import { useIntl } from "react-intl";

import { useAccount } from "../../auth/AuthProvider";
import { Badge, Button, cx, focusRing } from "../../design-system";
import type { MessageId } from "../../i18n/locales";
import { useFormat } from "../../lib/format";
import { daysOf, reasonName, unitsOf } from "./messages";
import { MOST, type Listed, type Suggestion } from "./purchases";

export interface PurchaseTableProps {
  rows: Suggestion[];
  state: Listed;
  /** Without the permission to decide, nothing can be chosen or changed. */
  canManage: boolean;
  chosen: Suggestion[];
  onChoose: (id: string, chosen: boolean) => void;
  onChooseAll: (chosen: boolean) => void;
  onQuantity: (of: Suggestion, from: HTMLElement) => void;
}

const COLUMNS = ["item", "location", "quantity", "stockout", "urgency", "receipt"] as const;

/** The suggestions in the order they came in, the most urgent first, each with the numbers behind its quantity. */
export function PurchaseTable({
  rows,
  state,
  canManage,
  chosen,
  onChoose,
  onChooseAll,
  onQuantity,
}: PurchaseTableProps) {
  const intl = useIntl();
  const format = useFormat();
  const [open, setOpen] = useState<string>();
  const ticked = new Set(chosen.map(({ id }) => id));
  const full = chosen.length >= MOST;
  const decided = state !== "proposed";
  const columns = COLUMNS.length + 1 + (canManage ? 1 : 0) + (decided ? 1 : 0);
  return (
    <div className="overflow-x-auto">
      <table className="w-full text-sm" aria-label={intl.formatMessage({ id: "purchases.title" })}>
        <thead className="text-left text-fg-muted">
          <tr>
            {canManage && (
              <th scope="col" className="pr-3">
                <AllBox
                  some={chosen.length > 0}
                  all={chosen.length > 0 && chosen.length === Math.min(rows.length, MOST)}
                  onChoose={onChooseAll}
                />
              </th>
            )}
            {COLUMNS.map((name) => (
              <th
                key={name}
                scope="col"
                className={name === "quantity" ? "pr-3 text-right" : "pr-3"}
              >
                {intl.formatMessage({ id: `purchases.column.${name}` })}
              </th>
            ))}
            {decided && (
              <th scope="col" className="pr-3">
                {intl.formatMessage({ id: "purchases.column.decision" })}
              </th>
            )}
            <th scope="col">{intl.formatMessage({ id: "inventory.column.details" })}</th>
          </tr>
        </thead>
        <tbody>
          {rows.map((row) => {
            const expanded = row.id === open;
            const named = (action: MessageId) =>
              intl.formatMessage(
                { id: "inventory.detailsOf" },
                {
                  action: intl.formatMessage({ id: action }),
                  item: row.item_code,
                  location: row.location_code,
                },
              );
            const details = expanded ? "inventory.hide" : "inventory.show";
            return (
              <Fragment key={row.id}>
                <tr className="border-t border-line-subtle align-top">
                  {canManage && (
                    <td className="py-2 pr-3">
                      <input
                        type="checkbox"
                        className={cx("mt-1 accent-accent", focusRing)}
                        aria-label={named("purchases.choose")}
                        aria-disabled={(full && !ticked.has(row.id)) || undefined}
                        checked={ticked.has(row.id)}
                        onChange={(event) => {
                          onChoose(row.id, event.target.checked);
                        }}
                      />
                    </td>
                  )}
                  <th scope="row" className="py-2 pr-3 text-left font-normal wrap-anywhere">
                    {row.item_code}
                  </th>
                  <td className="py-2 pr-3 wrap-anywhere">{row.location_code}</td>
                  <td className="py-2 pr-3 text-right tabular-nums">
                    {unitsOf(format, row.quantity)}
                    {row.quantity !== row.suggested_quantity && (
                      <span className="block text-fg-muted">
                        {intl.formatMessage(
                          { id: "purchases.calculated" },
                          { quantity: unitsOf(format, row.suggested_quantity) },
                        )}
                      </span>
                    )}
                  </td>
                  <td className="py-2 pr-3 tabular-nums">
                    {row.stockout_on === null
                      ? intl.formatMessage({ id: "purchases.noStockout" })
                      : format.day(row.stockout_on)}
                  </td>
                  <td className="py-2 pr-3">
                    <Badge tone={row.below_reorder_point ? "warning" : "neutral"}>
                      {intl.formatMessage({
                        id: row.below_reorder_point ? "purchases.below" : "purchases.notBelow",
                      })}
                    </Badge>
                  </td>
                  <td className="py-2 pr-3 tabular-nums">{format.day(row.expected_receipt)}</td>
                  {decided && (
                    <td className="py-2 pr-3">
                      <DecisionOf row={row} />
                    </td>
                  )}
                  <td className="py-2">
                    <div className="flex flex-wrap gap-2">
                      <Button
                        size="sm"
                        variant="secondary"
                        aria-expanded={expanded}
                        aria-label={named(details)}
                        onClick={() => {
                          setOpen(expanded ? undefined : row.id);
                        }}
                      >
                        {intl.formatMessage({ id: details })}
                      </Button>
                      {canManage && !decided && (
                        <Button
                          size="sm"
                          variant="secondary"
                          aria-label={named("purchases.quantity.change")}
                          onClick={(event) => {
                            onQuantity(row, event.currentTarget);
                          }}
                        >
                          {intl.formatMessage({ id: "purchases.quantity.change" })}
                        </Button>
                      )}
                    </div>
                  </td>
                </tr>
                {expanded && (
                  <tr>
                    <td colSpan={columns} className="py-3">
                      <Numbers row={row} />
                    </td>
                  </tr>
                )}
              </Fragment>
            );
          })}
        </tbody>
      </table>
    </div>
  );
}

function AllBox({
  some,
  all,
  onChoose,
}: {
  some: boolean;
  all: boolean;
  onChoose: (chosen: boolean) => void;
}) {
  const intl = useIntl();
  const box = useRef<HTMLInputElement>(null);
  useEffect(() => {
    if (box.current !== null) box.current.indeterminate = some && !all;
  }, [some, all]);
  return (
    <input
      ref={box}
      type="checkbox"
      className={cx("mt-1 accent-accent", focusRing)}
      aria-label={intl.formatMessage({ id: "purchases.chooseAll" }, { most: MOST })}
      checked={all}
      onChange={(event) => {
        onChoose(event.target.checked);
      }}
    />
  );
}

/** Who decided and when, and why it was rejected. The API has no names of people. */
function DecisionOf({ row }: { row: Suggestion }) {
  const intl = useIntl();
  const { me } = useAccount();
  return (
    <>
      {row.reason !== null && <span className="block">{reasonName(intl, row.reason)}</span>}
      {row.decided_at !== null && (
        <span className="block text-fg-muted">
          {intl.formatMessage(
            { id: "purchases.decided" },
            {
              by: intl.formatMessage({
                id: row.decided_by === me.user_id ? "planning.edits.you" : "planning.edits.other",
              }),
              when: intl.formatDate(row.decided_at, { dateStyle: "short", timeStyle: "short" }),
            },
          )}
        </span>
      )}
    </>
  );
}

/** How the quantity came about, in a sentence, and every number that it was made from. */
function Numbers({ row }: { row: Suggestion }) {
  const intl = useIntl();
  const format = useFormat();
  const about = (value: number) => format.number(value, { maximumFractionDigits: 2 });
  const none = intl.formatMessage({ id: "purchases.none" });
  const exact = (value: number | null) => (value === null ? none : unitsOf(format, value));
  const numbers: [MessageId, string][] = [
    ["purchases.detail.position", about(row.position)],
    ["inventory.column.reorder_point", about(row.reorder_point)],
    ["inventory.column.order_up_to", about(row.order_up_to)],
    ["purchases.detail.need", about(row.need)],
    ["purchases.detail.minimum", exact(row.minimum_order_quantity)],
    ["purchases.detail.lot", exact(row.lot_multiple)],
    ["purchases.detail.suggested", exact(row.suggested_quantity)],
    ["purchases.column.quantity", exact(row.quantity)],
    ["purchases.detail.order", format.day(row.order_date)],
    ["inventory.detail.lead_time", daysOf(intl, row.lead_time_days)],
    ["purchases.column.receipt", format.day(row.expected_receipt)],
  ];
  return (
    <div className="flex flex-col gap-3">
      <p>
        {intl.formatMessage(
          { id: "purchases.why" },
          {
            position: about(row.position),
            level: about(row.order_up_to),
            need: about(row.need),
            raised:
              row.minimum_order_quantity !== null && row.need < row.minimum_order_quantity
                ? unitsOf(format, row.minimum_order_quantity)
                : "no",
            lot: row.lot_multiple === null ? "none" : unitsOf(format, row.lot_multiple),
            suggested: unitsOf(format, row.suggested_quantity),
          },
        )}{" "}
        {row.quantity !== row.suggested_quantity &&
          intl.formatMessage(
            { id: "purchases.whyChanged" },
            { quantity: unitsOf(format, row.quantity) },
          )}
      </p>
      <dl className="grid gap-x-4 gap-y-1 md:grid-cols-[max-content_1fr]">
        {numbers.map(([id, value]) => (
          <Fragment key={id}>
            <dt className="text-fg-muted">{intl.formatMessage({ id })}</dt>
            <dd className="tabular-nums">{value}</dd>
          </Fragment>
        ))}
      </dl>
    </div>
  );
}
