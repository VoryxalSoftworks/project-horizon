import { Link } from "@tanstack/react-router";
import { useRef, useState } from "react";
import { useIntl } from "react-intl";
import { Badge, Button, Card } from "@horizon/web-kit/design-system";
import { Failure, useFormat, useLoad } from "@horizon/web-kit/lib";

import {
  changeSupplier,
  endSupplier,
  getSupplier,
  listShares,
  memberAddresses,
  type Supplier,
} from "./api";
import { Confirm } from "./Confirm";
import { supplierError } from "./messages";
import { NamesForm } from "./NamesForm";
import { PeopleCard } from "./PeopleCard";
import { Said } from "./Said";
import { ShareCard } from "./ShareCard";

interface SupplierPageProps {
  supplierId: string;
  /** Whether the reader may let people in, and sees their addresses. */
  canLetIn: boolean;
  /** Whether the reader decides what the supplier gets. */
  canShare: boolean;
  /** Whether the reader may read the members, whose addresses say who sent a forecast. */
  canReadMembers: boolean;
  onPrepared: (copyId: string) => void;
}

/** One supplier: who it is, who comes in for it, and what it gets. */
export function SupplierPage({
  supplierId,
  canLetIn,
  canShare,
  canReadMembers,
  onPrepared,
}: SupplierPageProps) {
  const intl = useIntl();
  const [round, setRound] = useState(0);
  const [said, setSaid] = useState<string>();
  const loaded = useLoad(
    async () => {
      const [supplier, shares, addresses] = await Promise.all([
        getSupplier(supplierId),
        listShares(supplierId),
        canReadMembers ? memberAddresses().catch(() => undefined) : undefined,
      ]);
      return { supplier, shares: shares.items, addresses: addresses ?? new Map<string, string>() };
    },
    `${supplierId}/${String(round)}`,
  );
  const changed = (words: string) => {
    setSaid(words);
    setRound((before) => before + 1);
  };
  return (
    <div className="flex max-w-6xl flex-col gap-4">
      <Link
        to="/suppliers"
        activeOptions={{ exact: true }}
        className="self-start text-sm text-accent underline"
      >
        {intl.formatMessage({ id: "suppliers.toList" })}
      </Link>
      {loaded.kind === "ready" && (
        <SupplierHeader supplier={loaded.value.supplier} canLetIn={canLetIn} onChanged={changed} />
      )}
      <Said text={said} turn={round} />
      {loaded.kind === "loading" && (
        <p role="status">{intl.formatMessage({ id: "common.loading" })}</p>
      )}
      {loaded.kind === "failed" && (
        <Failure
          code={loaded.code}
          message={supplierError}
          onRetry={() => {
            setSaid(undefined);
            setRound(round + 1);
          }}
        />
      )}
      {loaded.kind === "ready" && loaded.value.supplier.ended_at === null && (
        <>
          <section className="flex flex-col gap-4" aria-labelledby="shares">
            <div className="flex flex-wrap items-center justify-between gap-3">
              <h2 id="shares" className="text-lg font-semibold">
                {intl.formatMessage({ id: "suppliers.shares.title" })}
              </h2>
              {canShare && (
                <Link
                  to="/suppliers/$supplierId/shares/new"
                  params={{ supplierId }}
                  className="text-accent underline"
                >
                  {intl.formatMessage({ id: "suppliers.shares.new" })}
                </Link>
              )}
            </div>
            {loaded.value.shares.length === 0 && (
              <p>{intl.formatMessage({ id: "suppliers.shares.none" })}</p>
            )}
            {loaded.value.shares.map((share) => (
              <ShareCard
                key={share.id}
                share={share}
                canShare={canShare}
                addresses={loaded.value.addresses}
                onPrepared={onPrepared}
                onEnded={() => {
                  changed(
                    intl.formatMessage({ id: "suppliers.shares.ended" }, { name: share.name }),
                  );
                }}
              />
            ))}
          </section>
          {canLetIn && <PeopleCard supplier={loaded.value.supplier} />}
        </>
      )}
    </div>
  );
}

interface SupplierHeaderProps {
  supplier: Supplier;
  canLetIn: boolean;
  onChanged: (words: string) => void;
}

function SupplierHeader({ supplier, canLetIn, onChanged }: SupplierHeaderProps) {
  const intl = useIntl();
  const { date } = useFormat();
  const [open, setOpen] = useState<"change" | "end">();
  const changeButton = useRef<HTMLButtonElement>(null);
  const endButton = useRef<HTMLButtonElement>(null);
  const { code, name } = supplier;
  return (
    <>
      <div className="flex flex-wrap items-center justify-between gap-3">
        <div className="flex flex-col gap-1">
          <h1 className="text-2xl font-semibold wrap-anywhere">{name}</h1>
          <p className="text-fg-muted">
            {intl.formatMessage({ id: "suppliers.codeIs" }, { code })}{" "}
            {supplier.ended_at !== null && (
              <Badge>
                {intl.formatMessage(
                  { id: "suppliers.endedOn" },
                  { date: date(new Date(supplier.ended_at)) },
                )}
              </Badge>
            )}
          </p>
        </div>
        {canLetIn && supplier.ended_at === null && (
          <div className="flex flex-wrap gap-3">
            <Button
              ref={changeButton}
              variant="secondary"
              aria-expanded={open === "change"}
              onClick={() => {
                setOpen("change");
              }}
            >
              {intl.formatMessage({ id: "suppliers.change" })}
            </Button>
            <Button
              ref={endButton}
              variant="secondary"
              onClick={() => {
                setOpen("end");
              }}
            >
              {intl.formatMessage({ id: "suppliers.end" })}
            </Button>
          </div>
        )}
      </div>
      {open === "change" && (
        <Card title={intl.formatMessage({ id: "suppliers.change" })}>
          <NamesForm
            label={intl.formatMessage({ id: "suppliers.change" })}
            action={intl.formatMessage({ id: "suppliers.save" })}
            names={{ code, name }}
            onSend={async (names) => {
              await changeSupplier(supplier.id, names);
              onChanged(intl.formatMessage({ id: "suppliers.saved" }));
            }}
            onClose={() => {
              setOpen(undefined);
              changeButton.current?.focus();
            }}
          />
        </Card>
      )}
      {open === "end" && (
        <Confirm
          danger
          title={intl.formatMessage({ id: "suppliers.endAsk" }, { name })}
          action={intl.formatMessage({ id: "suppliers.end" })}
          onConfirm={async () => {
            await endSupplier(supplier.id);
            onChanged(intl.formatMessage({ id: "suppliers.endedSaid" }, { name }));
          }}
          onClose={() => {
            setOpen(undefined);
          }}
          onReturnFocus={() => {
            endButton.current?.focus();
          }}
        >
          <p>{intl.formatMessage({ id: "suppliers.endAbout" })}</p>
        </Confirm>
      )}
    </>
  );
}
