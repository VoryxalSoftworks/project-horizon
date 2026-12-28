import { Fragment, useEffect, useRef, useState } from "react";
import { useIntl, type IntlShape } from "react-intl";

import { Badge, Button, Card } from "../../design-system";
import type { MessageId } from "../../i18n/locales";
import { Failure } from "../../lib/Failure";
import { useFormat, type Formatters } from "../../lib/format";
import { MoreButton } from "../../lib/MoreButton";
import { usePages } from "../../lib/usePages";
import { listItemLocations, type Balances, type ItemLocation } from "./api";
import { daysOf, errorMessage, reasonMessage, stateName, stateTone } from "./messages";
import { ReadAgain } from "./ReadAgain";
import type { Picked } from "./view";

export interface ItemLocationsProps {
  runId: string;
  picked: Picked;
  /** The balances that the counts were made from, once they are read. */
  counted?: Balances;
  /** Reads the counts again. */
  onRecount: () => void;
  onClose: () => void;
}

/** The item-locations behind a count, or those of an item, the worst first. Takes the focus as it opens. */
export function ItemLocations({ runId, picked, counted, onRecount, onClose }: ItemLocationsProps) {
  const intl = useIntl();
  const [attempt, setAttempt] = useState(0);
  const what = JSON.stringify(picked);
  const pages = usePages(
    (cursor) => listItemLocations(runId, picked, cursor),
    `${what} ${String(attempt)}`,
  );
  const heading = useRef<HTMLHeadingElement>(null);
  useEffect(() => {
    heading.current?.focus();
  }, [what]);
  const again = () => {
    setAttempt((before) => before + 1);
    heading.current?.focus(); // the button that asked for it goes with the list
  };
  const [first] = pages.items;
  const differs =
    first !== undefined &&
    counted !== undefined &&
    first.balances.inventory_snapshot_id !== counted.inventory_snapshot_id;
  return (
    <section aria-labelledby="inventory-list" className="flex flex-col gap-4">
      <div className="flex flex-wrap items-center justify-between gap-3">
        <h2
          id="inventory-list"
          ref={heading}
          tabIndex={-1}
          className="text-lg font-semibold wrap-anywhere focus:outline-none"
        >
          {titleOf(intl, picked)}
        </h2>
        <Button size="sm" variant="secondary" onClick={onClose}>
          {intl.formatMessage({ id: "inventory.closeList" })}
        </Button>
      </div>
      {pages.state === "loading" && (
        <p role="status">{intl.formatMessage({ id: "common.loading" })}</p>
      )}
      {pages.state === "failed" && (
        <Failure code={pages.code ?? "unexpected"} message={errorMessage} onRetry={again} />
      )}
      {pages.state === "ready" && pages.items.length === 0 && (
        <p role="status">
          {intl.formatMessage({
            id: picked.item === undefined ? "inventory.none" : "inventory.itemNotFound",
          })}
        </p>
      )}
      {differs && (
        <div>
          <p role="status">{intl.formatMessage({ id: "inventory.differs" })}</p>
          <ReadAgain
            onClick={() => {
              onRecount();
              again();
            }}
          />
        </div>
      )}
      {pages.items.length > 0 && (
        <Card>
          <Table rows={pages.items.map(({ row }) => row)} />
          <MoreButton pages={pages} message={errorMessage} />
          {pages.code === "invalid_cursor" && <ReadAgain onClick={again} />}
        </Card>
      )}
    </section>
  );
}

/** "At risk, segment AX, location L1". */
function titleOf(intl: IntlShape, { state, segment, location, item }: Picked): string {
  if (item !== undefined) return intl.formatMessage({ id: "inventory.ofItem" }, { code: item });
  return [
    state !== undefined && stateName(intl, state),
    segment !== undefined && intl.formatMessage({ id: "inventory.inSegment" }, { code: segment }),
    location !== undefined &&
      intl.formatMessage({ id: "inventory.inLocation" }, { code: location }),
  ]
    .filter(Boolean)
    .join(", ");
}

const NUMBERS = ["available", "in_transit", "reorder_point", "order_up_to"] as const;
const COLUMNS = 9;

function Table({ rows }: { rows: ItemLocation[] }) {
  const intl = useIntl();
  const format = useFormat();
  const [open, setOpen] = useState<string>();
  const right = "pr-3 text-right";
  return (
    <div className="overflow-x-auto">
      <table className="w-full text-sm">
        <thead className="text-left text-fg-muted">
          <tr>
            <th scope="col" className="pr-3">
              {intl.formatMessage({ id: "inventory.column.item" })}
            </th>
            <th scope="col" className="pr-3">
              {intl.formatMessage({ id: "inventory.column.location" })}
            </th>
            <th scope="col" className="pr-3">
              {intl.formatMessage({ id: "inventory.column.state" })}
            </th>
            {NUMBERS.map((name) => (
              <th key={name} scope="col" className={right}>
                {intl.formatMessage({ id: `inventory.column.${name}` })}
              </th>
            ))}
            <th scope="col" className={right}>
              {intl.formatMessage({ id: "inventory.column.coverage" })}
            </th>
            <th scope="col">{intl.formatMessage({ id: "inventory.column.details" })}</th>
          </tr>
        </thead>
        <tbody>
          {rows.map((row) => {
            const key = JSON.stringify([row.item_code, row.location_code, row.demand_type]);
            const expanded = key === open;
            const action = expanded ? "inventory.hide" : "inventory.show";
            return (
              <Fragment key={key}>
                <tr className="border-t border-line-subtle align-top">
                  <th scope="row" className="py-2 pr-3 text-left font-normal wrap-anywhere">
                    {row.item_code}
                  </th>
                  <td className="py-2 pr-3 wrap-anywhere">
                    {row.location_code ?? intl.formatMessage({ id: "inventory.allLocations" })}
                  </td>
                  <td className="py-2 pr-3 whitespace-nowrap">
                    <Badge tone={stateTone(row.state)}>{stateName(intl, row.state)}</Badge>
                  </td>
                  {NUMBERS.map((name) => (
                    <td key={name} className={`py-2 tabular-nums ${right}`}>
                      {quantity(format, row[name])}
                    </td>
                  ))}
                  <td className={`py-2 tabular-nums ${right}`}>
                    {inDays(intl, row.coverage_days)}
                  </td>
                  <td className="py-2">
                    <Button
                      size="sm"
                      variant="secondary"
                      aria-expanded={expanded}
                      aria-label={intl.formatMessage(
                        {
                          id:
                            row.location_code === null
                              ? "inventory.detailsOfItem"
                              : "inventory.detailsOf",
                        },
                        {
                          action: intl.formatMessage({ id: action }),
                          item: row.item_code,
                          location: row.location_code,
                        },
                      )}
                      onClick={() => {
                        setOpen(expanded ? undefined : key);
                      }}
                    >
                      {intl.formatMessage({ id: action })}
                    </Button>
                  </td>
                </tr>
                {expanded && (
                  <tr>
                    <td colSpan={COLUMNS} className="py-3">
                      <Details row={row} />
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

function quantity({ number }: Formatters, value: number | null): string {
  return value === null ? "–" : number(value, { maximumFractionDigits: 1 });
}

function inDays(intl: IntlShape, value: number | null): string {
  return value === null ? "–" : daysOf(intl, value);
}

/** Why the item-location is in its state, in a sentence, and every number that says so. */
function Details({ row }: { row: ItemLocation }) {
  const intl = useIntl();
  const format = useFormat();
  const held = row.state !== "no_balance";
  // A column that the file does not have counts as 0, and says so.
  const sent = (value: number | null) =>
    held && value === null
      ? intl.formatMessage({ id: "inventory.notSent" })
      : quantity(format, value);
  const numbers: [MessageId, string][] = [
    ["inventory.detail.on_hand", quantity(format, row.on_hand)],
    ["inventory.detail.allocated", sent(row.allocated)],
    ["inventory.detail.blocked", sent(row.blocked)],
    ["inventory.column.available", quantity(format, row.available)],
    ["inventory.column.in_transit", sent(row.in_transit)],
    ["inventory.detail.on_order", sent(row.on_order)],
    ["inventory.detail.position", quantity(format, row.position)],
    ["inventory.column.reorder_point", quantity(format, row.reorder_point)],
    ["inventory.column.order_up_to", quantity(format, row.order_up_to)],
    ["inventory.detail.daily_demand", quantity(format, row.daily_demand)],
    ["inventory.column.coverage", inDays(intl, row.coverage_days)],
    ["inventory.detail.lead_time", inDays(intl, row.lead_time_days)],
    ["inventory.detail.review", inDays(intl, row.review_days)],
    ["inventory.detail.segment", row.segment ?? "–"],
  ];
  return (
    <div className="flex flex-col gap-3">
      <p>
        {row.state === "no_levels"
          ? intl.formatMessage({ id: reasonMessage(row.uncomputed) })
          : intl.formatMessage(
              { id: `inventory.why.${row.state}` },
              {
                gap: quantity(format, row.gap),
                covered: quantity(format, row.gap) === quantity(format, 0) ? "yes" : "no",
                days: row.gap_days === null ? "none" : inDays(intl, row.gap_days),
              },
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
