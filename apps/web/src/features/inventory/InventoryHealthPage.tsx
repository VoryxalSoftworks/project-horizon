import { Link } from "@tanstack/react-router";
import { type SyntheticEvent, useLayoutEffect, useRef, useState } from "react";
import { useIntl } from "react-intl";
import { Failure, MoreButton, useFormat, useLoad, usePages } from "@horizon/web-kit/lib";
import { Button, Card, SelectField, TextField } from "@horizon/web-kit/design-system";

import { listGroups, publishedRuns, type Balances, type Run } from "./api";
import { GroupTable } from "./GroupTable";
import { ItemLocations } from "./ItemLocations";
import { errorMessage } from "./messages";
import { ReadAgain } from "./ReadAgain";
import { groupsOf, pickedOf, type By, type View } from "./view";

export interface InventoryHealthPageProps {
  view: View;
  onView: (view: View) => void;
}

/** The newest stock balances next to the levels of the published forecast: what runs out, and what is too much. */
export function InventoryHealthPage({ view, onView }: InventoryHealthPageProps) {
  const intl = useIntl();
  const [attempt, setAttempt] = useState(0);
  const runs = useLoad(publishedRuns, String(attempt));
  const title = (
    <div className="flex flex-wrap items-center justify-between gap-3">
      <h1 className="text-2xl font-semibold">{intl.formatMessage({ id: "inventory.title" })}</h1>
      <Link to="/inventory/simulations" className="text-accent underline">
        {intl.formatMessage({ id: "simulations.title" })}
      </Link>
    </div>
  );
  if (runs.kind !== "ready")
    return (
      <div className="flex max-w-6xl flex-col gap-4">
        {title}
        {runs.kind === "loading" ? (
          <p role="status">{intl.formatMessage({ id: "common.loading" })}</p>
        ) : (
          <Failure
            code={runs.code}
            message={errorMessage}
            onRetry={() => {
              setAttempt((before) => before + 1);
            }}
          />
        )}
      </div>
    );
  const [first] = runs.value;
  const run = view.scope === undefined ? first : runs.value.find((one) => one.scope === view.scope);
  return (
    <div className="flex max-w-6xl flex-col gap-4">
      {title}
      {(runs.value.length > 1 || (first !== undefined && run === undefined)) && (
        <div className="max-w-xs">
          <SelectField
            label={intl.formatMessage({ id: "inventory.scope" })}
            value={run?.scope ?? ""}
            error={
              run === undefined ? intl.formatMessage({ id: "inventory.scopeGone" }) : undefined
            }
            onChange={(scope) => {
              if (scope !== "") onView({ scope });
            }}
          >
            {run === undefined && (
              <option value="">{intl.formatMessage({ id: "inventory.choose" })}</option>
            )}
            {runs.value.map(({ scope }) => (
              <option key={scope} value={scope}>
                {scope}
              </option>
            ))}
          </SelectField>
        </div>
      )}
      {first === undefined && (
        <p>
          {intl.formatMessage({ id: "inventory.noRun" })}{" "}
          <Link to="/forecast-runs" className="text-accent underline">
            {intl.formatMessage({ id: "review.runs.title" })}
          </Link>
        </p>
      )}
      {run !== undefined && <Health key={run.id} run={run} view={view} onView={onView} />}
    </div>
  );
}

function Health({ run, view, onView }: InventoryHealthPageProps & { run: Run }) {
  const intl = useIntl();
  const { day } = useFormat();
  const [attempt, setAttempt] = useState(0);
  const { by = "segment", segment, location } = view;
  const narrowed = JSON.stringify([segment, location]);
  const groups = usePages(
    (cursor) => listGroups(run.id, view, cursor),
    `${by} ${narrowed} ${String(attempt)}`,
  );
  const heading = useRef<HTMLHeadingElement>(null);
  const before = useRef(narrowed);
  useLayoutEffect(() => {
    if (before.current === narrowed) return;
    before.current = narrowed;
    heading.current?.focus(); // what narrowed the groups, a link or a button, is gone
  }, [narrowed]);
  const recount = () => {
    setAttempt((last) => last + 1);
  };
  const again = () => {
    recount();
    heading.current?.focus(); // the button that asked for it goes with the groups
  };
  const [head] = groups.items;
  const picked = pickedOf(view);

  return (
    <>
      <p className="text-fg-muted">
        {intl.formatMessage({ id: "inventory.forecast" }, { first: day(run.as_of) })}
        {head !== undefined && <BalancesDay balances={head.balances} />}
      </p>
      {head?.balances.old === true && (
        <p role="status" className="font-medium text-warning">
          {intl.formatMessage({ id: "inventory.old" })}{" "}
          <Link to="/data/uploads" className="underline">
            {intl.formatMessage({ id: "inventory.send" })}
          </Link>
        </p>
      )}
      <h2 ref={heading} tabIndex={-1} className="text-lg font-semibold focus:outline-none">
        {intl.formatMessage({ id: `inventory.by.${by}.title` })}
      </h2>
      <Controls view={view} by={by} onView={onView} />
      {groups.state === "loading" && (
        <p role="status">{intl.formatMessage({ id: "common.loading" })}</p>
      )}
      {groups.state === "failed" && (
        <Refusal code={groups.code ?? "unexpected"} view={view} onView={onView} onRetry={again} />
      )}
      {groups.state === "ready" && head === undefined && (
        <p role="status">{intl.formatMessage({ id: "inventory.none" })}</p>
      )}
      {head !== undefined && (
        <Card>
          <GroupTable
            groups={groups.items.map(({ group }) => group)}
            total={head.total}
            view={view}
            by={by}
          />
          <MoreButton pages={groups} message={errorMessage} />
          {groups.code === "invalid_cursor" && <ReadAgain onClick={again} />}
          <p className="mt-3 text-sm text-fg-muted">
            {by === "segment" && <>{intl.formatMessage({ id: "inventory.segments" })} </>}
            {intl.formatMessage({ id: "inventory.counted" })}
          </p>
        </Card>
      )}
      <FindItem view={view} onView={onView} />
      {picked !== undefined && groups.state !== "failed" && (
        <ItemLocations
          runId={run.id}
          picked={picked}
          counted={head?.balances}
          onRecount={recount}
          onClose={() => {
            onView(groupsOf(view));
            heading.current?.focus();
          }}
        />
      )}
    </>
  );
}

function BalancesDay({ balances }: { balances: Balances }) {
  const intl = useIntl();
  const { day } = useFormat();
  const [now] = useState(() => Date.now());
  const today = Math.floor(now / 86_400_000); // a day of the API is a UTC one
  const days = Math.max(0, today - Date.parse(`${balances.day}T00:00:00Z`) / 86_400_000);
  return <> {intl.formatMessage({ id: "inventory.balances" }, { day: day(balances.day), days })}</>;
}

/** Why there is nothing to show, and the way on: another view, a file to send, or to try again. */
function Refusal({
  code,
  view,
  onView,
  onRetry,
}: InventoryHealthPageProps & { code: string; onRetry: () => void }) {
  const intl = useIntl();
  if (code === "inventory_balances_missing")
    return (
      <p role="alert">
        {intl.formatMessage({ id: errorMessage(code) })}{" "}
        <Link to="/data/uploads" className="text-accent underline">
          {intl.formatMessage({ id: "inventory.send" })}
        </Link>
      </p>
    );
  if (code === "unknown_grouping")
    return (
      <div className="flex flex-wrap items-center gap-3">
        <p role="alert">{intl.formatMessage({ id: errorMessage(code) })}</p>
        <Button
          size="sm"
          variant="secondary"
          onClick={() => {
            onView({ scope: view.scope, segment: view.segment });
          }}
        >
          {intl.formatMessage({ id: "inventory.by.segment" })}
        </Button>
      </div>
    );
  return <Failure code={code} message={errorMessage} onRetry={onRetry} />;
}

/** What the groups are, and what they are narrowed to. */
function Controls({ view, by, onView }: InventoryHealthPageProps & { by: By }) {
  const intl = useIntl();
  const narrowed = (["segment", "location"] as const).filter((name) => view[name] !== undefined);
  return (
    <div className="flex flex-wrap items-center gap-3">
      <div
        role="group"
        aria-label={intl.formatMessage({ id: "inventory.by" })}
        className="flex gap-2"
      >
        {(["segment", "location"] as const).map((name) => (
          <Button
            key={name}
            size="sm"
            variant={name === by ? "primary" : "secondary"}
            aria-pressed={name === by}
            onClick={() => {
              if (name !== by) onView({ ...groupsOf(view), by: name });
            }}
          >
            {intl.formatMessage({ id: `inventory.by.${name}` })}
          </Button>
        ))}
      </div>
      {narrowed.map((name) => (
        <Button
          key={name}
          size="sm"
          variant="secondary"
          onClick={() => {
            onView({ ...groupsOf(view), [name]: undefined });
          }}
        >
          {intl.formatMessage({ id: `inventory.only.${name}` }, { code: view[name] })}
        </Button>
      ))}
    </div>
  );
}

function FindItem({ view, onView }: InventoryHealthPageProps) {
  const intl = useIntl();
  const [code, setCode] = useState(view.item ?? "");
  const [shown, setShown] = useState(view.item);
  if (shown !== view.item) {
    // The address changed: the field says what is shown, and keeps the focus.
    setShown(view.item);
    setCode(view.item ?? "");
  }
  const find = (event: SyntheticEvent) => {
    event.preventDefault();
    const item = code.trim();
    onView(item === "" ? groupsOf(view) : { ...groupsOf(view), item });
  };
  return (
    <form role="search" className="flex flex-wrap items-end gap-3" onSubmit={find}>
      <TextField
        label={intl.formatMessage({ id: "inventory.item" })}
        hint={intl.formatMessage({ id: "inventory.itemHint" })}
        value={code}
        maxLength={256}
        autoComplete="off"
        onChange={(event) => {
          setCode(event.target.value);
        }}
      />
      <Button type="submit" variant="secondary">
        {intl.formatMessage({ id: "inventory.find" })}
      </Button>
    </form>
  );
}
