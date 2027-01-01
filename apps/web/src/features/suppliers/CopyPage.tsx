import { Link } from "@tanstack/react-router";
import { useLayoutEffect, useRef, useState } from "react";
import { useIntl } from "react-intl";
import { Badge, Button } from "@horizon/web-kit/design-system";
import { Failure, useFormat, useLoad } from "@horizon/web-kit/lib";

import {
  getShare,
  getSupplier,
  lastPublished,
  memberAddresses,
  prepareCopies,
  withdrawCopy,
  type Copy,
  type Plan,
  type ShareDetail,
  type Supplier,
} from "./api";
import { Confirm } from "./Confirm";
import { hasNewerPlan, isOutdated, itemsIn } from "./copies";
import { CopyLines } from "./CopyLines";
import { COPY_TONES, copyFailure, supplierError } from "./messages";
import { useAsking, useOnce } from "./requests";
import { Said } from "./Said";
import { SendDialog } from "./SendDialog";
import { OpenWords } from "./ShareCard";
import { useCopies } from "./useCopies";

interface CopyPageProps {
  supplierId: string;
  copyId: string;
  canShare: boolean;
  canReadMembers: boolean;
  /** Another copy was asked for in the place of this one. */
  onPrepared: (copyId: string) => void;
}

interface Around {
  supplier: Supplier;
  share: ShareDetail;
  last: Plan | undefined;
  addresses: ReadonlyMap<string, string>;
}

/** One copy: what the supplier reads, or will read once it is sent from here. */
export function CopyPage({
  supplierId,
  copyId,
  canShare,
  canReadMembers,
  onPrepared,
}: CopyPageProps) {
  const intl = useIntl();
  const [round, setRound] = useState(0);
  const followed = useCopies([copyId]);
  const copy = followed.copies.get(copyId);
  const shareId = copy?.share_id;
  const ofSupplier = copy?.supplier_id ?? supplierId; // the address may name another
  const around = useLoad<Around | undefined>(
    async () => {
      if (shareId === undefined) return undefined;
      const [supplier, { share }, addresses] = await Promise.all([
        getSupplier(ofSupplier),
        getShare(shareId),
        canReadMembers ? memberAddresses().catch(() => undefined) : undefined,
      ]);
      const last = await lastPublished(share.scope);
      return { supplier, share, last, addresses: addresses ?? new Map<string, string>() };
    },
    // What is around a copy matters once it is prepared: a plan may have been published while it was.
    `${shareId ?? ""}/${String(copy?.status === "preparing")}/${String(round)}`,
  );
  const code =
    copy === undefined ? followed.code : around.kind === "failed" ? around.code : undefined;
  return (
    <div className="flex max-w-6xl flex-col gap-4">
      <Link
        to="/suppliers/$supplierId"
        params={{ supplierId: ofSupplier }}
        activeOptions={{ exact: true }}
        className="self-start text-sm text-accent underline"
      >
        {intl.formatMessage({ id: "suppliers.toSupplier" })}
      </Link>
      {code !== undefined && (
        <Failure
          code={code}
          message={supplierError}
          onRetry={() => {
            followed.refresh();
            setRound(round + 1);
          }}
        />
      )}
      {code === undefined && (copy === undefined || around.kind !== "ready") && (
        <p role="status">{intl.formatMessage({ id: "common.loading" })}</p>
      )}
      {copy !== undefined && around.kind === "ready" && around.value !== undefined && (
        <CopyView
          copy={copy}
          {...around.value}
          canShare={canShare}
          onChanged={followed.refresh}
          onPrepared={onPrepared}
        />
      )}
    </div>
  );
}

interface CopyViewProps extends Around {
  copy: Copy;
  canShare: boolean;
  onChanged: () => void;
  onPrepared: (copyId: string) => void;
}

function CopyView({
  copy,
  supplier,
  share,
  last,
  addresses,
  canShare,
  onChanged,
  onPrepared,
}: CopyViewProps) {
  const intl = useIntl();
  const { date } = useFormat();
  const [open, setOpen] = useState<"send" | "withdraw">();
  const [said, setSaid] = useState<string>();
  const [isRefused, setIsRefused] = useState(false); // the API said that it is out of date
  const heading = useRef<HTMLHeadingElement>(null);
  const button = useRef<HTMLButtonElement>(null);
  const again = useRef<HTMLButtonElement>(null);
  const focusTo = useRef<"button" | "heading" | "said">("button"); // once the question is closed
  const once = useOnce();
  const preparing = useAsking();
  const { status } = copy;
  const outdated = status === "ready" && (isRefused || isOutdated(copy, share, last));
  const newer = status === "open" && hasNewerPlan(copy, last);
  const maySend = canShare && status === "ready" && !outdated;
  const mayPrepare =
    canShare && share.ended_at === null && last !== undefined && status !== "preparing" && !maySend;
  const missing = new Set(copy.missing);
  const words = {
    preparing: intl.formatMessage({ id: "suppliers.copy.comesHere" }),
    ready: intl.formatMessage({ id: "suppliers.copy.preview" }, { name: supplier.name }),
    failed: intl.formatMessage({ id: copyFailure(copy.error_code) }),
    open: undefined,
    replaced: intl.formatMessage({ id: "suppliers.copy.replaced" }),
    withdrawn: intl.formatMessage({ id: "suppliers.copy.withdrawn" }),
  }[status];
  useLayoutEffect(() => {
    // The button that asked for this copy is gone, and had the focus.
    if (document.activeElement === document.body) heading.current?.focus();
  }, []);
  const ask = (what: "send" | "withdraw") => {
    focusTo.current = "button";
    setOpen(what);
  };
  const returnFocus = () => {
    if (focusTo.current === "heading") heading.current?.focus();
    if (focusTo.current === "button") (button.current ?? again.current)?.focus();
  };
  const done = (told: string) => {
    focusTo.current = "said"; // it takes the focus itself
    setOpen(undefined);
    setSaid(told);
    onChanged();
  };
  const close = (isUnsure: boolean) => {
    setOpen(undefined);
    if (!isUnsure) return;
    focusTo.current = "heading"; // the button may go once the copy is read again
    onChanged();
  };
  return (
    <>
      <header className="flex flex-col gap-1">
        <h1
          ref={heading}
          tabIndex={-1}
          className="text-2xl font-semibold wrap-anywhere focus:outline-none"
        >
          {copy.name}
        </h1>
        <p className="wrap-anywhere">
          {supplier.name}{" "}
          <Badge tone={COPY_TONES[status]}>
            {intl.formatMessage({ id: `suppliers.copy.status.${status}` })}
          </Badge>
        </p>
        <p className="text-sm text-fg-muted">
          {intl.formatMessage(
            { id: "suppliers.copy.ofPlan" },
            { date: date(new Date(copy.plan_published_at)) },
          )}
        </p>
      </header>
      <Said text={said} />
      {status === "open" && <OpenWords copy={copy} addresses={addresses} />}
      {words !== undefined && <p role="status">{words}</p>}
      {outdated && (
        <p role="alert" className="font-medium text-warning">
          {intl.formatMessage({ id: "suppliers.copy.outdated" })}
        </p>
      )}
      {newer && (
        <p className="font-medium text-warning">
          {intl.formatMessage({ id: "suppliers.copy.newerPlan" })}
        </p>
      )}
      {preparing.code !== undefined && (
        <p role="alert" className="font-medium text-danger">
          {intl.formatMessage({ id: supplierError(preparing.code) })}
        </p>
      )}
      {mayPrepare && (
        <Button
          ref={again}
          className="self-start"
          aria-disabled={preparing.asking}
          onClick={() => {
            preparing.ask(async () => {
              const ids = await once(share.id, (key) => prepareCopies([share.id], key));
              if (ids[0] !== undefined) onPrepared(ids[0]);
            });
          }}
        >
          {intl.formatMessage({
            id: outdated || status === "failed" ? "suppliers.copy.again" : "suppliers.copy.prepare",
          })}
        </Button>
      )}
      <CopyLines copy={copy} />
      {maySend && (
        <Button
          ref={button}
          className="self-start"
          onClick={() => {
            ask("send");
          }}
        >
          {intl.formatMessage({ id: "suppliers.send.to" }, { name: supplier.name })}
        </Button>
      )}
      {canShare && status === "open" && (
        <Button
          ref={button}
          variant="secondary"
          className="self-start"
          onClick={() => {
            ask("withdraw");
          }}
        >
          {intl.formatMessage({ id: "suppliers.copy.withdraw" })}
        </Button>
      )}
      {open === "send" && (
        <SendDialog
          chosen={[
            {
              copy,
              supplierName: supplier.name,
              items: itemsIn(copy, share),
              itemCodes: share.items.flatMap(({ item_code: code }) =>
                missing.has(code) ? [] : [code],
              ),
            },
          ]}
          onSent={() => {
            done(intl.formatMessage({ id: "suppliers.send.sent" }, { count: 1 }));
          }}
          onOutdated={() => {
            setOpen(undefined);
            setIsRefused(true);
          }}
          onClose={close}
          onReturnFocus={returnFocus}
        />
      )}
      {open === "withdraw" && (
        <Confirm
          danger
          title={intl.formatMessage({ id: "suppliers.copy.withdrawAsk" }, { name: supplier.name })}
          action={intl.formatMessage({ id: "suppliers.copy.withdraw" })}
          onConfirm={async () => {
            await withdrawCopy(copy.id);
            done(intl.formatMessage({ id: "suppliers.copy.withdrawnSaid" }));
          }}
          onClose={close}
          onReturnFocus={returnFocus}
        >
          <p>{intl.formatMessage({ id: "suppliers.copy.withdrawAbout" })}</p>
        </Confirm>
      )}
    </>
  );
}
