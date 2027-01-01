import { Link } from "@tanstack/react-router";
import { useId, useRef, useState } from "react";
import { useIntl } from "react-intl";
import { Button, Card, cx, focusRing } from "@horizon/web-kit/design-system";
import { Failure, MoreButton, useFormat, usePages } from "@horizon/web-kit/lib";

import { createSupplier, listSuppliers } from "./api";
import { supplierError } from "./messages";
import { NamesForm } from "./NamesForm";
import { useOnce } from "./requests";

const COLUMNS = ["code", "name", "people", "shares"] as const;
const ENDED_COLUMNS = ["code", "name", "ended"] as const;

interface SuppliersPageProps {
  /** Whether the reader may make a supplier, and let its people in. */
  canLetIn: boolean;
  /** Whether the reader decides what a supplier gets. */
  canShare: boolean;
  onMade: (supplierId: string) => void;
}

/** The suppliers that the organization shares forecasts with. */
export function SuppliersPage({ canLetIn, canShare, onMade }: SuppliersPageProps) {
  const intl = useIntl();
  const { number, date } = useFormat();
  const toggle = useId();
  const [ended, setEnded] = useState(false);
  const [round, setRound] = useState(0);
  const [making, setMaking] = useState(false);
  const button = useRef<HTMLButtonElement>(null);
  const heading = useRef<HTMLHeadingElement>(null);
  const once = useOnce();
  const pages = usePages(
    (cursor) => listSuppliers(ended, cursor),
    `${String(ended)}/${String(round)}`,
  );
  const title = intl.formatMessage({ id: "suppliers.title" });
  const columns = ended ? ENDED_COLUMNS : COLUMNS;
  return (
    <div className="flex max-w-6xl flex-col gap-4">
      <div className="flex flex-wrap items-center justify-between gap-3">
        <h1 ref={heading} tabIndex={-1} className="text-2xl font-semibold focus:outline-none">
          {title}
        </h1>
        <div className="flex flex-wrap items-center gap-4">
          {canShare && (
            <Link to="/suppliers/send" className="text-accent underline">
              {intl.formatMessage({ id: "suppliers.many.link" })}
            </Link>
          )}
          {canLetIn && (
            <Button
              ref={button}
              aria-expanded={making}
              onClick={() => {
                setMaking(true);
              }}
            >
              {intl.formatMessage({ id: "suppliers.new" })}
            </Button>
          )}
        </div>
      </div>
      <p className="text-fg-muted">{intl.formatMessage({ id: "suppliers.about" })}</p>
      {making && (
        <Card title={intl.formatMessage({ id: "suppliers.new" })}>
          <NamesForm
            label={intl.formatMessage({ id: "suppliers.new" })}
            action={intl.formatMessage({ id: "suppliers.make" })}
            onSend={async (names) => {
              const made = await once(names, (key) => createSupplier(names, key));
              onMade(made.id);
            }}
            onClose={() => {
              setMaking(false);
              button.current?.focus();
            }}
          />
        </Card>
      )}
      <div className="flex items-center gap-2">
        <input
          id={toggle}
          type="checkbox"
          className={cx("accent-accent", focusRing)}
          checked={ended}
          onChange={(event) => {
            setEnded(event.target.checked);
          }}
        />
        <label htmlFor={toggle} className="text-sm">
          {intl.formatMessage({ id: "suppliers.showEnded" })}
        </label>
      </div>
      {pages.state === "loading" && (
        <p role="status">{intl.formatMessage({ id: "common.loading" })}</p>
      )}
      {pages.state === "failed" && (
        <Failure
          code={pages.code ?? "unexpected"}
          message={supplierError}
          onRetry={() => {
            setRound(round + 1);
            heading.current?.focus(); // the button that asked for it goes
          }}
        />
      )}
      {pages.state === "ready" && pages.items.length === 0 && (
        <p>{intl.formatMessage({ id: ended ? "suppliers.noneEnded" : "suppliers.none" })}</p>
      )}
      {pages.items.length > 0 && (
        <Card>
          <div className="overflow-x-auto">
            <table aria-label={title} className="w-full text-sm">
              <thead className="text-left text-fg-muted">
                <tr>
                  {columns.map((name) => (
                    <th key={name} scope="col" className="pr-3">
                      {intl.formatMessage({ id: `suppliers.column.${name}` })}
                    </th>
                  ))}
                </tr>
              </thead>
              <tbody>
                {pages.items.map((supplier) => (
                  <tr key={supplier.id} className="border-t border-line-subtle">
                    <td className="py-2 pr-3">{supplier.code}</td>
                    <th scope="row" className="py-2 pr-3 text-left font-normal wrap-anywhere">
                      <Link
                        to="/suppliers/$supplierId"
                        params={{ supplierId: supplier.id }}
                        className="text-accent underline"
                      >
                        {supplier.name}
                      </Link>
                    </th>
                    {supplier.ended_at === null ? (
                      <>
                        <td className="py-2 pr-3 tabular-nums">{number(supplier.people)}</td>
                        <td className="py-2 tabular-nums">{number(supplier.shares)}</td>
                      </>
                    ) : (
                      <td className="py-2">{date(new Date(supplier.ended_at))}</td>
                    )}
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
          <MoreButton pages={pages} message={supplierError} />
        </Card>
      )}
    </div>
  );
}
