import { Link } from "@tanstack/react-router";
import { useId, useRef, useState, type ReactNode } from "react";
import { useIntl } from "react-intl";
import { ApiError, Failure, useFormat, useLoad } from "@horizon/web-kit/lib";
import { Button, Card, cx, focusRing, SelectField } from "@horizon/web-kit/design-system";

import { currentOf, isLater } from "../../lib/runs";
import {
  listData,
  listInventory,
  runsOf,
  startRun,
  type Data,
  type Inventory,
  type Run,
} from "./api";
import { errorMessage, keyName } from "./messages";
import {
  balancesFor,
  firstPeriods,
  later,
  requestOf,
  RULES,
  setupOf,
  type Balances,
  type History,
  type Months,
} from "./newRun";

/** Data with something in it: the API leaves the periods out when there is none. */
type Usable = Data & { history: History };

function usable(data: Data[]): Usable[] {
  return data.flatMap((one) => {
    const { first_period: first, last_period: last } = one;
    return first === null || last === null
      ? []
      : [{ ...one, history: { bucket: one.grain.bucket, first, last } }];
  });
}

/** Starts a forecast run on the tenant's data, with every value filled in. */
export function NewRunPage({ onStarted }: { onStarted: (runId: string) => void }) {
  const intl = useIntl();
  const [attempt, setAttempt] = useState(0);
  const loaded = useLoad(async () => {
    const [data, inventory, runs] = await Promise.all([
      listData(),
      listInventory(),
      runsOf("default"),
    ]);
    return { data: usable(data), inventory, runs };
  }, String(attempt));
  const reload = () => {
    setAttempt((before) => before + 1);
  };

  return (
    <div className="flex max-w-3xl flex-col gap-4">
      <Link to="/forecast-runs" className="text-sm text-accent underline">
        {intl.formatMessage({ id: "forecast.new.back" })}
      </Link>
      <h1 className="text-2xl font-semibold">{intl.formatMessage({ id: "forecast.new.title" })}</h1>
      {loaded.kind === "loading" && (
        <p role="status">{intl.formatMessage({ id: "common.loading" })}</p>
      )}
      {loaded.kind === "failed" && (
        <Failure code={loaded.code} message={errorMessage} onRetry={reload} />
      )}
      {loaded.kind === "ready" && loaded.value.data.length === 0 && (
        <>
          <p>{intl.formatMessage({ id: "forecast.new.noData" })}</p>
          <div className="flex flex-wrap items-center gap-4">
            <Button size="sm" variant="secondary" onClick={reload}>
              {intl.formatMessage({ id: "data.upload.refresh" })}
            </Button>
            <Link to="/data/uploads" className="text-accent underline">
              {intl.formatMessage({ id: "data.browser.uploads" })}
            </Link>
          </div>
        </>
      )}
      {loaded.kind === "ready" && loaded.value.data.length > 0 && (
        <NewRun {...loaded.value} onStarted={onStarted} onReload={reload} />
      )}
    </div>
  );
}

interface NewRunProps {
  data: Usable[];
  inventory: Inventory[];
  runs: Run[];
  onStarted: (runId: string) => void;
  onReload: () => void;
}

function NewRun({ data, inventory, runs: before, onStarted, onReload }: NewRunProps) {
  const intl = useIntl();
  const { day, date, number } = useFormat();
  const [snapshot, setSnapshot] = useState<string>();
  const [first, setFirst] = useState<string>();
  const [months, setMonths] = useState<Months>(12);
  const [ticked, setTicked] = useState<string>(); // the balances to use: none until they are asked for
  const [sending, setSending] = useState(false);
  const [code, setCode] = useState<string>();
  const [runs, setRuns] = useState(before);
  const [moved, setMoved] = useState(false); // another run was published since the page was opened
  const [same, setSame] = useState<{ run: Run; content: string }>();
  const sent = useRef({ content: "", key: "" });

  const chosen = data.find((one) => one.snapshot_id === snapshot) ?? data[0];
  if (chosen === undefined) return null;
  const { history, series } = chosen;
  const { bucket } = history;
  const rule = RULES[bucket];
  const offered = firstPeriods(history);
  const asOf = offered.find((one) => one === first) ?? offered[0];
  const lengths = Object.entries(rule.ahead).map(
    ([name, periods]) => [Number(name) as Months, periods] as const,
  );
  const length = lengths.find(([name]) => name === months) ?? lengths.at(-1);
  if (length === undefined) return null;
  const [ahead, horizon] = length;
  const setup = setupOf(history, asOf);
  const balances = balancesFor(chosen.grain, history, asOf, inventory);
  const withBalances = balances !== undefined && balances.id === ticked;
  const request =
    "lacking" in setup
      ? undefined
      : requestOf(
          chosen.snapshot_id,
          bucket,
          asOf,
          horizon,
          setup,
          withBalances ? ticked : undefined,
        );
  const content = JSON.stringify(request);
  const repeated = same !== undefined && same.content === content ? same.run : undefined;
  const lastDay = later(later(asOf, horizon, bucket), -1, "day");
  const periods = (count: number) =>
    intl.formatMessage({ id: "forecast.new.periods" }, { bucket, count });
  const nameOf = ({ grain, version, history: { first: from, last: to } }: Usable) => {
    const name = intl.formatMessage(
      { id: "forecast.new.dataName" },
      { bucket: grain.bucket, version, from: day(from), to: day(to) },
    );
    // Two can have the same kind of period: what their series are of tells them apart.
    return data.length === 1
      ? name
      : `${name}: ${intl.formatList(grain.keys.map((key) => keyName(intl, key)))}`;
  };

  async function start() {
    if (request === undefined || sending) return;
    setSending(true);
    setCode(undefined);
    try {
      const latest = await runsOf("default");
      const changed = currentOf(latest)?.id !== currentOf(runs)?.id;
      setRuns(latest);
      setMoved(changed);
      const found =
        repeated ??
        latest.find(
          (run) =>
            run.inventory_snapshot_id === (request.inventory_snapshot_id ?? null) &&
            run.snapshot_id === request.snapshot_id &&
            run.as_of === request.as_of &&
            run.horizon === request.horizon &&
            ["running", "completed"].includes(run.status),
        );
      if (found !== undefined) setSame({ run: found, content });
      if (changed || (found !== undefined && repeated === undefined)) {
        setSending(false); // the page says something new: it takes another click
        return;
      }
      if (sent.current.content !== content) sent.current = { content, key: crypto.randomUUID() };
      onStarted(await startRun(request, sent.current.key));
    } catch (error) {
      setCode(error instanceof ApiError ? error.code : "unexpected");
      setSending(false);
    }
  }

  return (
    <Card>
      <form
        className="flex flex-col gap-5"
        onSubmit={(event) => {
          event.preventDefault();
          void start();
        }}
      >
        <fieldset disabled={sending} className="flex flex-col gap-4">
          <SelectField
            label={intl.formatMessage({ id: "forecast.new.data" })}
            value={chosen.snapshot_id}
            onChange={setSnapshot}
          >
            {data.map((one) => (
              <option key={one.snapshot_id} value={one.snapshot_id}>
                {nameOf(one)}
              </option>
            ))}
          </SelectField>
          <p className="text-sm text-fg-muted">
            {intl.formatMessage(
              { id: "forecast.new.about" },
              { series, score: chosen.score ?? "–" },
            )}
          </p>
          <div className="flex flex-wrap items-center gap-3 text-sm text-fg-muted">
            <p>{intl.formatMessage({ id: "forecast.new.justLoaded" })}</p>
            <Button size="sm" variant="secondary" onClick={onReload}>
              {intl.formatMessage({ id: "data.upload.refresh" })}
            </Button>
          </div>
          <SelectField
            label={intl.formatMessage({ id: "forecast.new.first" }, { bucket })}
            value={asOf}
            onChange={setFirst}
          >
            {offered.map((one, index) => (
              <option key={one} value={one}>
                {index === 0 && one > history.last
                  ? intl.formatMessage({ id: "forecast.new.afterData" }, { day: day(one) })
                  : intl.formatMessage({ id: "forecast.new.current" }, { day: day(one) })}
              </option>
            ))}
          </SelectField>
          {asOf <= history.last && (
            <p className="text-sm">{intl.formatMessage({ id: "forecast.new.partial" })}</p>
          )}
          {asOf !== offered[0] && (
            <p className="text-sm">
              {intl.formatMessage(
                { id: "forecast.new.gap" },
                { from: day(offered[0]), to: day(later(asOf, -1, "day")) },
              )}
            </p>
          )}
          <SelectField
            label={intl.formatMessage({ id: "forecast.new.ahead" })}
            value={String(ahead)}
            onChange={(value) => {
              setMonths(Number(value) as Months);
            }}
          >
            {lengths.map(([name]) => (
              <option key={name} value={name}>
                {intl.formatMessage({ id: "forecast.new.months" }, { count: name })}
              </option>
            ))}
          </SelectField>
          {horizon > rule.tested && (
            <p className="text-sm text-fg-muted">
              {intl.formatMessage(
                { id: "forecast.new.measured" },
                { periods: periods(rule.tested) },
              )}
            </p>
          )}
          {balances !== undefined && (
            <BalancesChoice
              balances={balances}
              checked={withBalances}
              onChange={(checked) => {
                setTicked(checked ? balances.id : undefined);
              }}
            />
          )}
        </fieldset>

        {"lacking" in setup ? (
          <p role="status" className="font-medium">
            {intl.formatMessage({ id: "forecast.new.lacking" }, { bucket, count: setup.lacking })}
          </p>
        ) : (
          <>
            <p className="font-medium">
              {intl.formatMessage(
                { id: "forecast.new.summary" },
                { series, from: day(asOf), to: day(lastDay) },
              )}
            </p>
            <details className="text-sm">
              <summary className="cursor-pointer">
                {intl.formatMessage({ id: "forecast.new.how" })}
              </summary>
              <p className="mt-2">
                {intl.formatMessage(
                  { id: "forecast.new.howText" },
                  {
                    window: periods(setup.window),
                    tests: number(setup.tests),
                    tested: periods(rule.tested),
                    lagFirst: number(rule.lag[0]),
                    lagLast: periods(rule.lag[1]),
                  },
                )}
              </p>
            </details>
            <Publication asOf={asOf} current={currentOf(runs)} withBalances={withBalances} />
          </>
        )}

        {moved && (
          <p role="alert" className="font-medium">
            {intl.formatMessage({ id: "forecast.new.moved" })}
          </p>
        )}
        {repeated !== undefined && (
          <p role="alert" className="font-medium">
            {intl.formatMessage(
              { id: "forecast.new.same" },
              {
                status: repeated.status,
                date: date(new Date(repeated.created_at)),
                link: (text: ReactNode) => (
                  <Link
                    key="link"
                    to="/forecast-runs/$runId"
                    params={{ runId: repeated.id }}
                    className="text-accent underline"
                  >
                    {text}
                  </Link>
                ),
              },
            )}
          </p>
        )}
        {code !== undefined && (
          <p role="alert" className="text-sm font-medium text-danger">
            {intl.formatMessage({ id: errorMessage(code) })}
            {code === "run_limit_reached" && (
              <>
                {" "}
                <Link to="/forecast-runs" className="text-accent underline">
                  {intl.formatMessage({ id: "forecast.error.run_limit_reached.link" })}
                </Link>
              </>
            )}
          </p>
        )}
        <Button
          type="submit"
          className="self-start"
          disabled={request === undefined}
          aria-disabled={sending}
        >
          {intl.formatMessage({
            id: repeated === undefined ? "forecast.new.start" : "forecast.new.startAnyway",
          })}
        </Button>
      </form>
    </Card>
  );
}

/** Offers the stock balances. Unticked at first: wrong balances raise a forecast (04-forecasting-engine.md §4.2). */
function BalancesChoice({
  balances: { grain, version, first_day: first, last_day: last },
  checked,
  onChange,
}: {
  balances: Balances;
  checked: boolean;
  onChange: (checked: boolean) => void;
}) {
  const intl = useIntl();
  const { day } = useFormat();
  const id = useId();
  return (
    <div className="flex items-start gap-2">
      <input
        id={id}
        type="checkbox"
        className={cx("mt-1 accent-accent", focusRing)}
        checked={checked}
        aria-describedby={`${id}-about`}
        onChange={(event) => {
          onChange(event.target.checked);
        }}
      />
      <div>
        <label htmlFor={id} className="text-sm font-medium">
          {intl.formatMessage({ id: "forecast.new.inventory" })}
        </label>
        <p id={`${id}-about`} className="text-sm text-fg-muted">
          {intl.formatMessage(
            { id: "forecast.new.inventoryAbout" },
            { bucket: grain.bucket, version, from: day(first), to: day(last) },
          )}
        </p>
      </div>
    </div>
  );
}

/** What the run changes for everyone when it ends: it is published by itself. */
function Publication({
  asOf,
  current,
  withBalances,
}: {
  asOf: string;
  current: Run | undefined;
  withBalances: boolean;
}) {
  const intl = useIntl();
  const { date, day } = useFormat();
  // It would start now, so with the same first period it is the later one.
  const next = { id: "", as_of: asOf, created_at: new Date().toISOString() };
  const kept = current !== undefined && isLater(current, next);
  return (
    <div className="flex flex-col gap-2 text-sm">
      <p>
        {current === undefined
          ? intl.formatMessage({ id: "forecast.new.firstPublished" })
          : kept
            ? intl.formatMessage({ id: "forecast.new.notPublished" }, { day: day(current.as_of) })
            : intl.formatMessage(
                { id: "forecast.new.replaces" },
                { date: date(new Date(current.published_at ?? current.created_at)) },
              )}
      </p>
      {current !== undefined &&
        current.inventory_snapshot_id !== null &&
        !withBalances &&
        !kept && <p>{intl.formatMessage({ id: "forecast.new.noInventory" })}</p>}
    </div>
  );
}
