import { Link } from "@tanstack/react-router";
import { useRef, useState } from "react";
import { useIntl } from "react-intl";
import { Badge, Button, Card, cx, focusRing } from "@horizon/web-kit/design-system";
import { PeriodRange } from "@horizon/web-kit/forecast";
import { Failure, MoreButton, useFormat, useLoad, usePages } from "@horizon/web-kit/lib";

import {
  currentShares,
  listShares,
  listSuppliers,
  prepareCopies,
  type Copy,
  type Share,
} from "./api";
import { isSettled, itemsIn } from "./copies";
import { CopyLines } from "./CopyLines";
import { COPY_TONES, copyFailure, supplierError } from "./messages";
import { useAsking, useOnce } from "./requests";
import { Said } from "./Said";
import { SendDialog, type ToSend } from "./SendDialog";
import { ShareWords } from "./ShareCard";
import { useCopies } from "./useCopies";

const AT_ONCE = 200; // copies that the API prepares and sends in one request

/** A copy that was asked for here, with what it was asked of. */
interface Asked {
  copyId: string;
  share: Share;
}

/** Forecasts for several suppliers at once: choose them, look at the numbers, and send them together. */
export function SendManyPage() {
  const intl = useIntl();
  const [asked, setAsked] = useState<Asked[]>();
  const [left, setLeft] = useState<ReadonlySet<string>>(new Set()); // the shares not to send now
  const [said, setSaid] = useState<string>();
  const heading = useRef<HTMLHeadingElement>(null);
  const [round, setRound] = useState(0);
  const once = useOnce();
  const names = useLoad(
    async () => new Map((await listSuppliers(false)).items.map(({ id, name }) => [id, name])),
    String(round),
  );
  const prepare = async (shares: readonly Share[]) => {
    const ids = shares.map(({ id }) => id);
    const copies = await once(ids, (key) => prepareCopies(ids, key));
    setSaid(undefined);
    setAsked(
      shares.flatMap((share, index) => {
        const copyId = copies[index];
        return copyId === undefined ? [] : [{ copyId, share }];
      }),
    );
    heading.current?.focus(); // the button that was pressed goes
  };
  const choose = () => {
    setAsked(undefined);
    setLeft(new Set());
    heading.current?.focus();
  };
  /** As the shares are now: what ended meanwhile is left out, and said. */
  const prepareAgain = async (ids: readonly string[]) => {
    const now = await currentShares(ids);
    const shares = ids.flatMap((id) => now.get(id) ?? []);
    if (shares.length > 0) await prepare(shares);
    else choose();
    const count = ids.length - shares.length;
    if (count > 0) setSaid(intl.formatMessage({ id: "suppliers.many.ended" }, { count }));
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
      <h1 ref={heading} tabIndex={-1} className="text-2xl font-semibold focus:outline-none">
        {intl.formatMessage({ id: "suppliers.many.title" })}
      </h1>
      <p className="text-fg-muted">{intl.formatMessage({ id: "suppliers.many.about" })}</p>
      <Said text={said} turn={round} />
      {names.kind === "loading" && (
        <p role="status">{intl.formatMessage({ id: "common.loading" })}</p>
      )}
      {names.kind === "failed" && (
        <Failure
          code={names.code}
          message={supplierError}
          onRetry={() => {
            setRound(round + 1);
          }}
        />
      )}
      {names.kind === "ready" &&
        (asked === undefined ? (
          <Choice names={names.value} onPrepare={prepare} />
        ) : (
          <Prepared
            key={asked[0]?.copyId}
            asked={asked}
            names={names.value}
            left={left}
            onLeft={setLeft}
            onAgain={prepareAgain}
            onLeave={() => {
              setSaid(undefined);
              choose();
            }}
            onSent={(count) => {
              choose();
              setSaid(intl.formatMessage({ id: "suppliers.send.sent" }, { count }));
              setRound(round + 1);
            }}
          />
        ))}
    </div>
  );
}

interface ChoiceProps {
  names: ReadonlyMap<string, string>;
  onPrepare: (shares: Share[]) => Promise<void>;
}

function Choice({ names, onPrepare }: ChoiceProps) {
  const intl = useIntl();
  const { number } = useFormat();
  const [round, setRound] = useState(0);
  const [chosen, setChosen] = useState<ReadonlyMap<string, Share>>(new Map());
  const preparing = useAsking();
  const pages = usePages((cursor) => listShares(undefined, cursor), String(round));
  const isFull = chosen.size >= AT_ONCE;
  const choose = (share: Share, isChosen: boolean) => {
    setChosen((before) => {
      const next = new Map(before);
      if (isChosen) next.set(share.id, share);
      else next.delete(share.id);
      return next;
    });
  };
  if (pages.state === "loading")
    return <p role="status">{intl.formatMessage({ id: "common.loading" })}</p>;
  if (pages.state === "failed")
    return (
      <Failure
        code={pages.code ?? "unexpected"}
        message={supplierError}
        onRetry={() => {
          setRound(round + 1);
        }}
      />
    );
  if (pages.items.length === 0) return <p>{intl.formatMessage({ id: "suppliers.many.none" })}</p>;
  return (
    <Card>
      <fieldset className="flex flex-col gap-3">
        <legend className="mb-2 font-medium">
          {intl.formatMessage({ id: "suppliers.many.choose" }, { most: AT_ONCE })}
        </legend>
        <Button
          size="sm"
          variant="secondary"
          className="self-start"
          onClick={() => {
            const all = pages.items.slice(0, AT_ONCE);
            setChosen(chosen.size > 0 ? new Map() : new Map(all.map((one) => [one.id, one])));
          }}
        >
          {intl.formatMessage(
            { id: chosen.size > 0 ? "suppliers.many.chooseNone" : "suppliers.many.chooseAll" },
            { count: Math.min(AT_ONCE, pages.items.length) },
          )}
        </Button>
        <ul className="flex flex-col gap-2">
          {pages.items.map((share) => {
            const isChosen = chosen.has(share.id);
            return (
              <li key={share.id}>
                <label className="flex items-start gap-2">
                  <input
                    type="checkbox"
                    className={cx("mt-1 accent-accent", focusRing)}
                    checked={isChosen}
                    disabled={!isChosen && isFull}
                    onChange={(event) => {
                      choose(share, event.target.checked);
                    }}
                  />
                  <span className="wrap-anywhere">
                    <span className="font-medium">{names.get(share.supplier_id) ?? ""}</span>
                    {" · "}
                    {share.name}{" "}
                    <span className="text-fg-muted">
                      (<ShareWords share={share} />)
                    </span>
                  </span>
                </label>
              </li>
            );
          })}
        </ul>
      </fieldset>
      <MoreButton pages={pages} message={supplierError} />
      {preparing.code !== undefined && (
        <p role="alert" className="mt-3 font-medium text-danger">
          {intl.formatMessage({ id: supplierError(preparing.code) })}
        </p>
      )}
      <div className="mt-4 flex flex-wrap items-center gap-3">
        <Button
          aria-disabled={chosen.size === 0 || preparing.asking}
          onClick={() => {
            if (chosen.size > 0) preparing.ask(() => onPrepare([...chosen.values()]));
          }}
        >
          {intl.formatMessage({ id: "suppliers.many.prepare" }, { count: chosen.size })}
        </Button>
        <p role="status" className="text-fg-muted">
          {intl.formatMessage(
            { id: "suppliers.many.chosen" },
            { count: chosen.size, number: number(chosen.size) },
          )}
        </p>
      </div>
    </Card>
  );
}

interface PreparedProps {
  asked: readonly Asked[];
  names: ReadonlyMap<string, string>;
  /** The shares that are not to be sent. */
  left: ReadonlySet<string>;
  onLeft: (left: ReadonlySet<string>) => void;
  /** Prepares these shares once more. */
  onAgain: (shareIds: readonly string[]) => Promise<void>;
  onLeave: () => void;
  onSent: (count: number) => void;
}

/** How much of what is shared the plan lacks: seen before anybody opens the numbers, which say what it is. */
function Lacks({ copy }: { copy: Copy }) {
  const intl = useIntl();
  const lacks = [
    ["suppliers.many.missing", copy.missing?.length ?? 0],
    ["suppliers.many.missingLocations", copy.missing_locations?.length ?? 0],
  ] as const;
  return lacks.map(
    ([words, count]) =>
      count > 0 && (
        <span key={words} className="block text-sm font-medium text-warning">
          {intl.formatMessage({ id: words }, { count })}
        </span>
      ),
  );
}

const COLUMNS = ["send", "supplier", "forecast", "status", "items", "periods", "numbers"] as const;

/** What was prepared, each with its numbers to look at, until it is sent. */
function Prepared({ asked, names, left, onLeft, onAgain, onLeave, onSent }: PreparedProps) {
  const intl = useIntl();
  const { number } = useFormat();
  const { copies, code, refresh } = useCopies(asked.map(({ copyId }) => copyId));
  const [looking, setLooking] = useState<string>();
  const [isSending, setIsSending] = useState(false);
  const [isOutdated, setIsOutdated] = useState(false);
  const [isUnsure, setIsUnsure] = useState(false); // whether they were sent
  const button = useRef<HTMLButtonElement>(null);
  const again = useRef<HTMLButtonElement>(null);
  const preparing = useAsking();

  const rows = asked.map(({ copyId, share }) => {
    const copy = copies.get(copyId);
    // It was changed after this page read it, so what is known of its items is not what the copy has.
    const isChanged = copy?.status === "ready" && copy.share_revision !== share.revision;
    return { copyId, share, copy, isChanged, canGo: copy?.status === "ready" && !isChanged };
  });
  const done = rows.filter(({ copy }) => copy !== undefined && isSettled(copy)).length;
  const isReady = done === rows.length;
  const unsent = rows.filter(({ copy }) => copy?.status !== "open");
  const isSent = unsent.length < rows.length; // some are, though the answer was lost
  const words = () => {
    if (isSent) return "suppliers.many.someSent";
    if (isReady) return "suppliers.many.ready";
    return isUnsure ? "common.loading" : "suppliers.many.preparing";
  };
  const nameOf = (share: Share) => names.get(share.supplier_id) ?? "";
  const toSend = rows.flatMap(({ copy, share, canGo }): ToSend[] =>
    copy !== undefined && canGo && !left.has(share.id)
      ? [{ copy, supplierName: nameOf(share), items: itemsIn(copy, share) }]
      : [],
  );
  const hasProblem = isOutdated || (isReady && unsent.some(({ canGo }) => !canGo));

  return (
    <Card title={intl.formatMessage({ id: "suppliers.many.prepared" })}>
      <div className="flex flex-col items-start gap-4">
        <p role="status">{intl.formatMessage({ id: words() })}</p>
        {!isReady && (
          <p className="text-fg-muted">
            {intl.formatMessage(
              { id: "suppliers.many.progress" },
              { done: number(done), all: number(rows.length) },
            )}
          </p>
        )}
        {code !== undefined && <Failure code={code} message={supplierError} onRetry={refresh} />}
        <div className="w-full overflow-x-auto">
          <table
            aria-label={intl.formatMessage({ id: "suppliers.many.prepared" })}
            className="w-full text-sm"
          >
            <thead className="text-left text-fg-muted">
              <tr>
                {COLUMNS.map((name) => (
                  <th key={name} scope="col" className="pr-3">
                    {intl.formatMessage({ id: `suppliers.many.column.${name}` })}
                  </th>
                ))}
              </tr>
            </thead>
            <tbody>
              {rows.map(({ copyId, share, copy, isChanged, canGo }) => {
                const of = { supplier: nameOf(share), name: share.name };
                return (
                  <tr key={copyId} className="border-t border-line-subtle align-top">
                    <td className="py-2 pr-3">
                      <input
                        type="checkbox"
                        aria-label={intl.formatMessage({ id: "suppliers.many.sendThis" }, of)}
                        className={cx("accent-accent", focusRing)}
                        disabled={!canGo}
                        checked={canGo && !left.has(share.id)}
                        onChange={(event) => {
                          const next = new Set(left);
                          if (event.target.checked) next.delete(share.id);
                          else next.add(share.id);
                          onLeft(next);
                        }}
                      />
                    </td>
                    <th scope="row" className="py-2 pr-3 text-left font-normal wrap-anywhere">
                      {of.supplier}
                    </th>
                    <td className="py-2 pr-3 wrap-anywhere">{share.name}</td>
                    <td className="py-2 pr-3">
                      <State copy={copy} isChanged={isChanged} />
                    </td>
                    <td className="py-2 pr-3 tabular-nums">
                      {copy !== undefined && canGo && number(itemsIn(copy, share))}
                      {copy !== undefined && canGo && <Lacks copy={copy} />}
                    </td>
                    <td className="py-2 pr-3">
                      {copy?.until != null && (
                        <PeriodRange from={copy.periods?.[0]} until={copy.until} />
                      )}
                    </td>
                    <td className="py-2">
                      {canGo && (
                        <Button
                          size="sm"
                          variant="secondary"
                          aria-expanded={looking === copyId}
                          aria-label={intl.formatMessage({ id: "suppliers.many.lookAt" }, of)}
                          onClick={() => {
                            setLooking(looking === copyId ? undefined : copyId);
                          }}
                        >
                          {intl.formatMessage({
                            id: looking === copyId ? "common.close" : "suppliers.many.look",
                          })}
                        </Button>
                      )}
                    </td>
                  </tr>
                );
              })}
            </tbody>
          </table>
        </div>
        <Look rows={rows} looking={looking} nameOf={nameOf} />
        {hasProblem && (
          <p role="alert" className="font-medium text-warning">
            {intl.formatMessage({
              id: isOutdated ? "suppliers.many.outdated" : "suppliers.many.someFailed",
            })}
          </p>
        )}
        {preparing.code !== undefined && (
          <p role="alert" className="font-medium text-danger">
            {intl.formatMessage({ id: supplierError(preparing.code) })}
          </p>
        )}
        <div className="flex flex-wrap gap-3">
          {!isOutdated && (
            <Button
              ref={button}
              aria-disabled={!isReady || toSend.length === 0}
              onClick={() => {
                if (isReady && toSend.length > 0) setIsSending(true);
              }}
            >
              {intl.formatMessage({ id: "suppliers.many.send" }, { count: toSend.length })}
            </Button>
          )}
          {hasProblem && (
            <Button
              ref={again}
              variant={isOutdated ? "primary" : "secondary"}
              aria-disabled={preparing.asking}
              onClick={() => {
                preparing.ask(() => onAgain(unsent.map(({ share }) => share.id)));
              }}
            >
              {intl.formatMessage({ id: "suppliers.many.again" })}
            </Button>
          )}
          <Button variant="secondary" onClick={onLeave}>
            {intl.formatMessage({ id: "suppliers.many.back" })}
          </Button>
        </div>
      </div>
      {isSending && (
        <SendDialog
          chosen={toSend}
          onSent={() => {
            onSent(toSend.length);
          }}
          onOutdated={() => {
            setIsSending(false);
            setIsOutdated(true);
          }}
          onClose={(failed) => {
            setIsSending(false);
            if (!failed) return;
            setIsUnsure(true);
            refresh();
          }}
          onReturnFocus={() => {
            (button.current ?? again.current)?.focus();
          }}
        />
      )}
    </Card>
  );
}

function State({ copy, isChanged }: { copy: Copy | undefined; isChanged: boolean }) {
  const intl = useIntl();
  const status = copy?.status ?? "preparing";
  const problem =
    status === "failed"
      ? copyFailure(copy?.error_code ?? null)
      : isChanged
        ? "suppliers.failed.supplier_copy_outdated"
        : undefined;
  return (
    <>
      <Badge tone={COPY_TONES[status]}>
        {intl.formatMessage({ id: `suppliers.copy.status.${status}` })}
      </Badge>
      {problem !== undefined && (
        <p className="mt-1 text-fg-muted">{intl.formatMessage({ id: problem })}</p>
      )}
    </>
  );
}

interface LookProps {
  rows: readonly { copyId: string; share: Share; copy: Copy | undefined }[];
  looking: string | undefined;
  nameOf: (share: Share) => string;
}

/** The numbers of one of them, as its supplier will see them. */
function Look({ rows, looking, nameOf }: LookProps) {
  const intl = useIntl();
  const row = rows.find(({ copyId }) => copyId === looking);
  if (row?.copy === undefined) return null;
  return (
    <section aria-labelledby="look" className="flex w-full flex-col gap-3">
      <h3 id="look" className="font-semibold">
        {intl.formatMessage({ id: "suppliers.copy.preview" }, { name: nameOf(row.share) })}
      </h3>
      <CopyLines copy={row.copy} />
    </section>
  );
}
