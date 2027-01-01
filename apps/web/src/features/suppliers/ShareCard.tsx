import { Link } from "@tanstack/react-router";
import { useRef, useState } from "react";
import { useIntl } from "react-intl";
import { Button, Card } from "@horizon/web-kit/design-system";
import { PeriodRange } from "@horizon/web-kit/forecast";
import { Failure, useFormat, useLoad } from "@horizon/web-kit/lib";

import { useAccount } from "../../auth/AuthProvider";
import {
  currentCopies,
  endShare,
  lastPublished,
  prepareCopies,
  type Copy,
  type Share,
} from "./api";
import { Confirm } from "./Confirm";
import { hasNewerPlan } from "./copies";
import { copyFailure, supplierError, whoDid } from "./messages";
import { useAsking, useOnce } from "./requests";
import { useCopies } from "./useCopies";

interface ShareCardProps {
  share: Share;
  canShare: boolean;
  addresses: ReadonlyMap<string, string>;
  onPrepared: (copyId: string) => void;
  onEnded: () => void;
}

/** One thing that a supplier gets: what it covers, the copy it reads, and the one that waits to be sent. */
export function ShareCard({ share, canShare, addresses, onPrepared, onEnded }: ShareCardProps) {
  const intl = useIntl();
  const [round, setRound] = useState(0);
  const [isEnding, setIsEnding] = useState(false);
  const endButton = useRef<HTMLButtonElement>(null);
  const once = useOnce();
  const preparing = useAsking();
  const read = useLoad(
    async () => {
      const [copies, last] = await Promise.all([
        currentCopies(share.id),
        lastPublished(share.scope),
      ]);
      return { ...copies, last };
    },
    `${share.id}/${String(round)}`,
  );
  const coming = read.kind === "ready" ? read.value.coming : undefined;
  const { copies } = useCopies(coming?.status === "preparing" ? [coming.id] : []);
  const waiting = coming && (copies.get(coming.id) ?? coming);
  const { name } = share;
  return (
    <Card
      title={name}
      headingLevel={3}
      actions={
        canShare && (
          <div className="flex flex-wrap items-center gap-3">
            <Link
              to="/suppliers/$supplierId/shares/$shareId"
              params={{ supplierId: share.supplier_id, shareId: share.id }}
              aria-label={intl.formatMessage({ id: "suppliers.shares.changeOf" }, { name })}
              className="text-accent underline"
            >
              {intl.formatMessage({ id: "suppliers.change" })}
            </Link>
            <Button
              ref={endButton}
              size="sm"
              variant="secondary"
              aria-label={intl.formatMessage({ id: "suppliers.shares.endOf" }, { name })}
              onClick={() => {
                setIsEnding(true);
              }}
            >
              {intl.formatMessage({ id: "suppliers.shares.end" })}
            </Button>
          </div>
        )
      }
    >
      <div className="flex flex-col items-start gap-3">
        <p className="text-fg-muted">
          <ShareWords share={share} />
        </p>
        {read.kind === "loading" && (
          <p role="status">{intl.formatMessage({ id: "common.loading" })}</p>
        )}
        {read.kind === "failed" && (
          <Failure
            code={read.code}
            message={supplierError}
            onRetry={() => {
              setRound(round + 1);
            }}
          />
        )}
        {read.kind === "ready" && (
          <>
            {read.value.open === undefined ? (
              <p>{intl.formatMessage({ id: "suppliers.copy.noneOpen" })}</p>
            ) : (
              <>
                <OpenWords copy={read.value.open} addresses={addresses} />
                {hasNewerPlan(read.value.open, read.value.last) && (
                  <p className="font-medium text-warning">
                    {intl.formatMessage({ id: "suppliers.copy.newerPlan" })}
                  </p>
                )}
                <CopyLink copy={read.value.open} words="suppliers.copy.seeOpen" />
              </>
            )}
            {waiting !== undefined && (
              <>
                <p>
                  {intl.formatMessage({
                    id:
                      waiting.status === "failed"
                        ? copyFailure(waiting.error_code)
                        : waiting.status === "preparing"
                          ? "suppliers.copy.preparing"
                          : "suppliers.copy.waits",
                  })}
                </p>
                {waiting.status !== "failed" && (
                  <CopyLink
                    copy={waiting}
                    words={canShare ? "suppliers.copy.seeAndSend" : "suppliers.copy.seeWaiting"}
                  />
                )}
              </>
            )}
            {canShare && read.value.last === undefined && (
              <p>{intl.formatMessage({ id: "suppliers.error.supplier_plan_not_found" })}</p>
            )}
            {canShare && read.value.last !== undefined && (
              <Button
                size="sm"
                aria-label={intl.formatMessage({ id: "suppliers.copy.prepareOf" }, { name })}
                aria-disabled={preparing.asking}
                onClick={() => {
                  preparing.ask(async () => {
                    const ids = await once(share.id, (key) => prepareCopies([share.id], key));
                    if (ids[0] !== undefined) onPrepared(ids[0]);
                  });
                }}
              >
                {intl.formatMessage({ id: "suppliers.copy.prepare" })}
              </Button>
            )}
            {preparing.code !== undefined && (
              <p role="alert" className="font-medium text-danger">
                {intl.formatMessage({ id: supplierError(preparing.code) })}
              </p>
            )}
          </>
        )}
      </div>
      {isEnding && (
        <Confirm
          danger
          title={intl.formatMessage({ id: "suppliers.shares.endAsk" }, { name })}
          action={intl.formatMessage({ id: "suppliers.shares.end" })}
          onConfirm={async () => {
            await endShare(share.id);
            onEnded();
          }}
          onClose={() => {
            setIsEnding(false);
          }}
          onReturnFocus={() => {
            endButton.current?.focus();
          }}
        >
          <p>{intl.formatMessage({ id: "suppliers.shares.endAbout" })}</p>
        </Confirm>
      )}
    </Card>
  );
}

/** "12 items, 8 periods, all locations added up". */
export function ShareWords({ share }: { share: Share }) {
  const intl = useIntl();
  const locations = share.locations?.length ?? 0;
  const where = share.by_location ? "byLocation" : locations > 0 ? "someLocations" : "allLocations";
  return intl.formatMessage(
    { id: `suppliers.shares.words.${where}` },
    {
      items: share.lines / (share.by_location ? Math.max(1, locations) : 1),
      periods: share.periods,
      locations,
    },
  );
}

/** What the supplier reads now: since when, who sent it, and how many people have opened it. */
export function OpenWords({
  copy,
  addresses,
}: {
  copy: Copy;
  addresses: ReadonlyMap<string, string>;
}) {
  const intl = useIntl();
  const { date } = useFormat();
  const { me } = useAccount();
  return (
    <div className="flex flex-col gap-1">
      <p>
        {intl.formatMessage(
          { id: "suppliers.copy.sent" },
          {
            who: whoDid(intl, copy.sent_by, me.user_id, addresses),
            when: date(new Date(copy.sent_at ?? copy.requested_at)),
          },
        )}{" "}
        {intl.formatMessage(
          { id: "suppliers.copy.openings" },
          {
            people: copy.openings,
            first: copy.first_opened_at === null ? "" : date(new Date(copy.first_opened_at)),
          },
        )}
      </p>
      {copy.until !== null && (
        <p className="text-fg-muted">
          {intl.formatMessage({ id: "suppliers.copy.periods" })}{" "}
          <PeriodRange from={copy.periods?.[0]} until={copy.until} />
        </p>
      )}
    </div>
  );
}

function CopyLink({
  copy,
  words,
}: {
  copy: Copy;
  words: "suppliers.copy.seeOpen" | "suppliers.copy.seeAndSend" | "suppliers.copy.seeWaiting";
}) {
  const intl = useIntl();
  return (
    <Link
      to="/suppliers/$supplierId/forecasts/$copyId"
      params={{ supplierId: copy.supplier_id, copyId: copy.id }}
      className="text-accent underline"
    >
      {intl.formatMessage({ id: words }, { name: copy.name })}
    </Link>
  );
}
