import { Link } from "@tanstack/react-router";
import { type SyntheticEvent, useLayoutEffect, useRef, useState } from "react";
import { useIntl } from "react-intl";

import { Button, Card, TextField } from "../../design-system";
import { ExportButton } from "../../lib/ExportButton";
import { Failure } from "../../lib/Failure";
import { useFormat } from "../../lib/format";
import { MoreButton } from "../../lib/MoreButton";
import { useLoad, type Loaded } from "../../lib/useLoad";
import { AutomaticCalculations } from "./AutomaticCalculations";
import { Changed } from "./Changed";
import { purchaseError } from "./messages";
import { lostDecision, QuantityDialog, RejectDialog, ReleaseDialog } from "./PurchaseForms";
import {
  LISTS,
  MOST,
  readCalculations,
  requestReleaseExport,
  type Calculations,
  type PurchaseView,
  type Suggestion,
} from "./purchases";
import { PurchaseTable } from "./PurchaseTable";
import { ReadAgain } from "./ReadAgain";
import { usePurchases, type Outcome, type Purchases } from "./usePurchases";

export interface PurchasesPageProps {
  view: PurchaseView;
  /** Whether the person decides and releases; everyone else reads. */
  canManage: boolean;
  onView: (view: PurchaseView) => void;
}

type Open =
  | { kind: "reject"; of: Suggestion[] }
  | { kind: "quantity"; of: Suggestion }
  /** Without `of`, all that are accepted. */
  | { kind: "release"; of?: Suggestion[] };

/** What to buy, the most urgent first: to review, change, accept or reject, and to release to the ERP. */
export function PurchasesPage({ view, canManage, onView }: PurchasesPageProps) {
  const intl = useIntl();
  const { state = "proposed" } = view;
  const list = usePurchases(view);
  const { pages, rows, chosen, outcome, away } = list;
  const calculations = useLoad(readCalculations, String(list.round));
  const [open, setOpen] = useState<Open>();
  const opener = useRef<HTMLElement>(null);
  const ended = useRef(false); // what the dialog was for has an outcome
  const said = useRef<HTMLDivElement>(null);
  const heading = useRef<HTMLHeadingElement>(null);
  useLayoutEffect(() => {
    if (outcome === undefined) return;
    ended.current = true;
    // The rows, or the button, that had the focus are gone. On another list the person is doing something else, and
    // keeps it, unless it went with the rows that are read again.
    if (!away || document.activeElement === document.body) said.current?.focus();
  }, [outcome, away]);

  const show = (next: Open, from: HTMLElement) => {
    if (list.sending) return; // one request at a time
    opener.current = from;
    ended.current = false;
    setOpen(next);
  };
  const dialog = {
    onClose: () => {
      setOpen(undefined);
    },
    onReturnFocus: () => {
      (ended.current ? said : opener).current?.focus();
    },
  };
  const now = (decision: { kind: "accept" | "reopen" }) => {
    void list.onDecide(decision, chosen).then((code) => {
      if (code !== undefined) list.onFailed(code);
    });
  };
  const readAgain = () => {
    list.onReadAgain();
    heading.current?.focus(); // the button that asked for it goes with the list
  };

  return (
    <div className="flex max-w-6xl flex-col gap-4">
      <div className="flex flex-wrap items-center justify-between gap-3">
        <h1 className="text-2xl font-semibold">{intl.formatMessage({ id: "purchases.title" })}</h1>
        <Link to="/purchases/releases" className="text-accent underline">
          {intl.formatMessage({ id: "purchases.releases.title" })}
        </Link>
      </div>
      <AutomaticCalculations canManage={canManage} />
      {state === "proposed" && <From calculations={calculations} />}
      <div
        role="group"
        aria-label={intl.formatMessage({ id: "purchases.lists" })}
        className="flex flex-wrap gap-2"
      >
        {LISTS.map((name) => (
          <Button
            key={name}
            size="sm"
            variant={name === state ? "primary" : "secondary"}
            aria-pressed={name === state}
            onClick={() => {
              if (name !== state)
                onView({ ...view, state: name === "proposed" ? undefined : name });
            }}
          >
            {intl.formatMessage({ id: `purchases.list.${name}` })}
          </Button>
        ))}
      </div>
      <Narrow view={view} onView={onView} />
      <h2 ref={heading} tabIndex={-1} className="text-lg font-semibold focus:outline-none">
        {intl.formatMessage({ id: `purchases.list.${state}` })}
      </h2>
      <div ref={said} role="status" tabIndex={-1} className="font-medium focus:outline-none">
        {outcome !== undefined && <Said outcome={outcome} away={away} />}
      </div>
      {outcome?.kind === "changed" && <Changed changes={outcome.changes} />}
      {outcome?.kind === "released" && (
        <ExportButton
          key={outcome.release.id}
          request={(format) => requestReleaseExport(outcome.release.id, format)}
          action={intl.formatMessage({ id: "purchases.releases.download" })}
          message={purchaseError}
        />
      )}
      {canManage && (rows.length > 0 || pages.state === "loading") && (
        <Actions
          state={state}
          list={list}
          onAccept={() => {
            now({ kind: "accept" });
          }}
          onReopen={() => {
            now({ kind: "reopen" });
          }}
          onOpen={show}
        />
      )}
      {pages.state === "loading" && (
        <p role="status">{intl.formatMessage({ id: "common.loading" })}</p>
      )}
      {pages.state === "failed" && (
        <Failure code={pages.code ?? "unexpected"} message={purchaseError} onRetry={readAgain} />
      )}
      {pages.state === "ready" && rows.length === 0 && (
        <p>{intl.formatMessage({ id: emptyOf(view, calculations) })}</p>
      )}
      {rows.length > 0 && (
        <Card>
          <PurchaseTable
            rows={rows}
            state={state}
            canManage={canManage}
            chosen={chosen}
            onChoose={list.choose}
            onChooseAll={list.chooseAll}
            onQuantity={(of, from) => {
              show({ kind: "quantity", of }, from);
            }}
          />
          <MoreButton pages={{ ...pages, items: rows }} message={purchaseError} />
          {pages.code === "invalid_cursor" && <ReadAgain onClick={readAgain} />}
        </Card>
      )}
      {open?.kind === "reject" && (
        <RejectDialog
          {...dialog}
          count={open.of.length}
          onReject={(reason) => list.onDecide({ kind: "reject", reason }, open.of)}
        />
      )}
      {open?.kind === "quantity" && (
        <QuantityDialog
          {...dialog}
          of={open.of}
          onChange={(quantity) => list.onQuantity(open.of, quantity)}
        />
      )}
      {open?.kind === "release" && (
        <ReleaseDialog
          {...dialog}
          onClose={() => {
            dialog.onClose();
            list.onReleaseClosed();
          }}
          count={open.of?.length}
          onRelease={(key) => list.onRelease(open.of, key)}
        />
      )}
    </div>
  );
}

/** Which calculation the proposals are of, and whether a newer one is on its way or failed. */
function From({ calculations }: { calculations: Loaded<Calculations> }) {
  const intl = useIntl();
  const { day } = useFormat();
  if (calculations.kind !== "ready") return null; // the list stands without it
  const { newest, completed } = calculations.value;
  return (
    <p className="text-fg-muted">
      {completed?.order_date != null &&
        completed.balance_day !== null &&
        intl.formatMessage(
          { id: "purchases.from" },
          { order: day(completed.order_date), balances: day(completed.balance_day) },
        )}{" "}
      {newest?.status === "running" && intl.formatMessage({ id: "purchases.running" })}
      {newest?.status === "failed" &&
        intl.formatMessage(
          { id: "purchases.failed" },
          { reason: intl.formatMessage({ id: purchaseError(newest.error_code ?? "") }) },
        )}
    </p>
  );
}

function emptyOf({ state = "proposed", item, location }: PurchaseView, read: Loaded<Calculations>) {
  if (item !== undefined || location !== undefined) return "inventory.none";
  if (state !== "proposed" || read.kind !== "ready") return `purchases.empty.${state}` as const;
  const { completed } = read.value;
  if (completed === undefined) return "purchases.empty.noCalculation";
  return completed.proposed === 0 ? "purchases.empty.nothingToBuy" : "purchases.empty.proposed";
}

function Said({ outcome, away }: { outcome: Outcome; away: boolean }) {
  const intl = useIntl();
  switch (outcome.kind) {
    case "done":
      return intl.formatMessage({ id: `purchases.done.${outcome.what}` }, { count: outcome.count });
    case "released":
      if (outcome.earlier)
        return intl.formatMessage(
          { id: "purchases.done.release.earlier" },
          { lines: outcome.release.lines },
        );
      return intl.formatMessage(
        { id: "purchases.done.release" },
        { lines: outcome.release.lines, left: outcome.release.left },
      );
    case "changed":
      return (
        <p className="text-warning">
          {intl.formatMessage(
            { id: away ? "purchases.changed.away" : "purchases.changed" },
            { count: outcome.changes.length },
          )}
        </p>
      );
    case "gone":
      return <p className="text-warning">{intl.formatMessage({ id: "purchases.gone" })}</p>;
    case "unknown":
      return (
        <p className="text-warning">{intl.formatMessage({ id: "purchases.release.unknown" })}</p>
      );
    case "failed": {
      const lost = lostDecision(outcome.code);
      const words = lost !== undefined && away ? "purchases.lost.away" : lost;
      return (
        <p className="text-danger">
          {intl.formatMessage({ id: words ?? purchaseError(outcome.code) })}
        </p>
      );
    }
  }
}

interface ActionsProps {
  state: keyof typeof ACTIONS;
  list: Purchases;
  onAccept: () => void;
  onReopen: () => void;
  onOpen: (open: Open, from: HTMLElement) => void;
}

const ACTIONS = {
  proposed: ["accept", "reject"],
  accepted: ["release", "releaseAll", "reopen"],
  rejected: ["reopen"],
} as const;

/** How many are chosen, and what can be done with them. */
function Actions({ state, list, onAccept, onReopen, onOpen }: ActionsProps) {
  const intl = useIntl();
  const { chosen, sending } = list;
  const act = (name: (typeof ACTIONS)[typeof state][number], from: HTMLElement) => {
    if (sending) return;
    if (name === "accept") onAccept();
    else if (name === "reopen") onReopen();
    else if (name === "reject") onOpen({ kind: "reject", of: chosen }, from);
    else onOpen({ kind: "release", of: name === "release" ? chosen : undefined }, from);
  };
  return (
    <div className="flex flex-wrap items-center gap-3">
      {ACTIONS[state].map((name, place) => (
        <Button
          key={name}
          size="sm"
          variant={place === 0 ? "primary" : "secondary"}
          disabled={name !== "releaseAll" && chosen.length === 0}
          aria-disabled={sending || undefined}
          onClick={(event) => {
            act(name, event.currentTarget);
          }}
        >
          {intl.formatMessage({ id: `purchases.${name}` })}
        </Button>
      ))}
      <p role="status" className="text-sm text-fg-muted">
        {intl.formatMessage(
          { id: "purchases.chosen" },
          { count: chosen.length, full: chosen.length >= MOST ? "yes" : "no" },
        )}
      </p>
    </div>
  );
}

function Narrow({ view, onView }: Pick<PurchasesPageProps, "view" | "onView">) {
  const intl = useIntl();
  const { item = "", location = "" } = view;
  const [codes, setCodes] = useState({ item, location });
  const [shown, setShown] = useState({ item, location });
  if (shown.item !== item || shown.location !== location) {
    // The address changed: the fields say what is shown, and keep the focus.
    setShown({ item, location });
    setCodes({ item, location });
  }
  const find = (event: SyntheticEvent) => {
    event.preventDefault();
    const given = { item: codes.item.trim(), location: codes.location.trim() };
    onView({
      ...view,
      item: given.item === "" ? undefined : given.item,
      location: given.location === "" ? undefined : given.location,
    });
  };
  return (
    <form role="search" className="flex flex-wrap items-end gap-3" onSubmit={find}>
      {(["item", "location"] as const).map((name) => (
        <TextField
          key={name}
          label={intl.formatMessage({ id: `purchases.find.${name}` })}
          value={codes[name]}
          maxLength={64}
          autoComplete="off"
          onChange={(event) => {
            setCodes({ ...codes, [name]: event.target.value });
          }}
        />
      ))}
      <Button type="submit" variant="secondary">
        {intl.formatMessage({ id: "purchases.find" })}
      </Button>
    </form>
  );
}
