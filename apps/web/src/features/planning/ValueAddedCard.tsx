import { useEffect, useId, useRef, useState, type ReactNode } from "react";
import { useIntl } from "react-intl";

import { useAccount } from "../../auth/AuthProvider";
import { Badge, Button, Card, cx, focusRing } from "../../design-system";
import type { MessageId } from "../../i18n/locales";
import { Failure } from "../../lib/Failure";
import { useFormat } from "../../lib/format";
import { SelectField } from "../../lib/SelectField";
import { useLoad } from "../../lib/useLoad";
import type { Plan } from "./api";
import { errorMessage, levelLabel } from "./messages";
import {
  coverageOf,
  directionOf,
  inOrder,
  readValueAdded,
  thinness,
  type Adjuster,
  type Share,
  type ValueAdded,
} from "./valueAdded";
import { HIERARCHIES, levelName, rowsOf, type DemandType, type Levels } from "./view";

export interface ValueAddedCardProps {
  plan: Plan;
  levels: Levels;
  /** The demand types of the plan; null when they are not known. */
  types: readonly DemandType[] | null;
  /** They are not known yet, and the grid is about to say them. */
  typesAwaited: boolean;
  /** The demand that the grid shows, for a plan of several. */
  type: DemandType | undefined;
}

/** Whether the edits of a plan brought it closer to what was sold. Only a frozen plan is ever compared; a published one
 * says when it freezes. */
export function ValueAddedCard(props: ValueAddedCardProps) {
  const intl = useIntl();
  const { day } = useFormat();
  const { status, freezes_at } = props.plan;
  if (status === "frozen") return <Result {...props} />;
  if (status !== "published") return null;
  return (
    <Card title={intl.formatMessage({ id: "planning.value.title" })}>
      <p>
        {freezes_at !== null &&
          // It is the first day of the plan, whatever the time zone of the browser.
          `${intl.formatMessage({ id: "planning.value.freezes" }, { day: day(freezes_at.slice(0, 10)) })} `}
        {intl.formatMessage({ id: "planning.value.afterwards" })}
      </p>
    </Card>
  );
}

function Result({ plan, levels, types, typesAwaited, type }: ValueAddedCardProps) {
  const intl = useIntl();
  const [chosen, setChosen] = useState("");
  const [attempt, setAttempt] = useState(0);
  /** There is a result, so there are levels to choose: they stay while another one is read. */
  const [offered, setOffered] = useState(false);
  const content = useRef<HTMLDivElement>(null);
  const [level] = rowsOf(chosen);
  const asked = typesAwaited ? undefined : type;
  const found = useLoad(
    () => readValueAdded(plan.id, level, asked),
    JSON.stringify([plan.id, chosen, asked, attempt]),
  );
  const reasonOf = useReason();
  const value = found.kind === "ready" ? found.value : undefined;
  const measuredAt = value?.measured_at ?? null;
  if (measuredAt !== null && !offered) setOffered(true);
  // The card asks again once the types are known.
  const isEarly = found.kind === "failed" && found.code === "demand_type_required" && typesAwaited;
  const isLoading = found.kind === "loading" || isEarly;
  return (
    <Card
      title={intl.formatMessage({ id: "planning.value.title" })}
      actions={
        measuredAt !== null && (
          <Badge tone={value?.final === true ? "neutral" : "accent"}>
            {intl.formatMessage({
              id: value?.final === true ? "planning.value.final" : "planning.value.provisional",
            })}
          </Badge>
        )
      }
    >
      <div ref={content} tabIndex={-1} className="flex flex-col gap-4 focus:outline-none">
        {offered && (
          <div className="flex flex-col items-start gap-1">
            <SelectField
              label={intl.formatMessage({ id: "planning.value.level" })}
              value={chosen}
              onChange={setChosen}
            >
              <option value="">{intl.formatMessage({ id: "planning.value.series" })}</option>
              {HIERARCHIES.flatMap((hierarchy) =>
                [...levels[hierarchy]]
                  .sort((one, other) => other.level - one.level)
                  .map((one) => ({ hierarchy, level: one.level })),
              ).map((one) => (
                <option key={levelName(one)} value={levelName(one)}>
                  {levelLabel(intl, one, levels)}
                </option>
              ))}
            </SelectField>
            <p className="text-fg-muted">
              {intl.formatMessage({ id: "planning.value.levelHint" })}
            </p>
          </div>
        )}
        {/* Always there, so that a screen reader hears what each level says. */}
        <p
          role="status"
          className={cx("empty:sr-only", measuredAt !== null && "text-base font-medium")}
        >
          {isLoading && intl.formatMessage({ id: "common.loading" })}
          {value !== undefined &&
            (measuredAt === null ? reasonOf(value) : intl.formatMessage({ id: headlineOf(value) }))}
        </p>
        {found.kind === "failed" && !isEarly && (
          <Failure
            code={found.code}
            message={(one) =>
              one === "unauthenticated" ? errorMessage(one) : "planning.value.unread"
            }
            onRetry={() => {
              setAttempt((before) => before + 1);
              content.current?.focus(); // the button is gone
            }}
          />
        )}
        {value !== undefined && measuredAt !== null && (
          <Measured value={value} measuredAt={measuredAt} ofSeveral={types?.length !== 1} />
        )}
      </div>
    </Card>
  );
}

const REASONS: Partial<Record<NonNullable<ValueAdded["awaits"]>, MessageId>> = {
  period: "planning.value.awaits.period",
  demand: "planning.value.awaits.demand",
  published_late: "planning.value.awaits.publishedLate",
  demand_late: "planning.value.awaits.demandLate",
  level: "planning.value.awaits.level",
};

/** Why there is no result, in words; an API that does not say it leaves what has to happen first. */
function useReason() {
  const intl = useIntl();
  const { day } = useFormat();
  return ({ awaits, expected_from }: ValueAdded) =>
    intl.formatMessage(
      { id: REASONS[awaits ?? "freeze"] ?? "planning.value.afterwards" },
      { day: typeof expected_from === "string" ? day(expected_from) : undefined },
    );
}

/** What the edits did, in a sentence. */
function headlineOf(value: ValueAdded): MessageId {
  const { added, adjusters } = value;
  if (coverageOf(value).compared === 0 || added === null) return "planning.value.nothing";
  if (adjusters?.length === 0) return "planning.value.headline.none";
  return `planning.value.headline.${directionOf(added)}`;
}

interface MeasuredProps {
  value: ValueAdded;
  measuredAt: string;
  /** The plan has several kinds of demand: the card says which one this is. */
  ofSeveral: boolean;
}

function Measured({ value, measuredAt, ofSeveral }: MeasuredProps) {
  const intl = useIntl();
  const { number, date, day } = useFormat();
  const amounts = useAmounts();
  const { forecast_error, plan_error, added, periods, demand_type } = value;
  const covered = coverageOf(value);
  const thin = thinness(value);
  const isCompared = covered.compared > 0;
  const adjusters = value.adjusters ?? [];
  return (
    <>
      {ofSeveral && demand_type !== null && (
        <p>
          {intl.formatMessage(
            { id: "planning.value.demand" },
            { type: intl.formatMessage({ id: `data.value.${demand_type}` }) },
          )}
        </p>
      )}
      {isCompared && forecast_error !== null && plan_error !== null && added !== null && (
        <>
          <dl className="grid grid-cols-[repeat(auto-fit,minmax(11rem,1fr))] gap-3">
            <Figure term={intl.formatMessage({ id: "planning.value.forecastError" })}>
              {amounts.share(forecast_error)}
            </Figure>
            <Figure term={intl.formatMessage({ id: "planning.value.planError" })}>
              {amounts.share(plan_error)}
            </Figure>
            <Figure term={intl.formatMessage({ id: "planning.value.added" })}>
              <Effect share={added} />
            </Figure>
          </dl>
          <p className="text-fg-muted">
            {intl.formatMessage({
              id: added.percent === null ? "planning.value.noPercent" : "planning.value.about",
            })}
          </p>
        </>
      )}
      {isCompared && thin !== undefined && (
        <p className="font-medium text-warning">
          {intl.formatMessage({ id: `planning.value.thin.${thin}` })}
        </p>
      )}
      {isCompared && adjusters.length > 0 && <Adjusters adjusters={adjusters} />}
      <div className="flex flex-col gap-1">
        <p>
          {intl.formatMessage(
            { id: "planning.value.compared" },
            {
              part: number(covered.part, { style: "percent", maximumFractionDigits: 1 }),
              periods: periods.length,
              first: day(periods[0] ?? ""),
              last: day(periods.at(-1) ?? ""),
            },
          )}{" "}
          {intl.formatMessage(
            { id: "planning.value.leftOut" },
            {
              any: covered.missing + covered.censored > 0 ? "yes" : "no",
              missing: covered.missing,
              censored: covered.censored,
            },
          )}
        </p>
        <p className="text-fg-muted">
          {intl.formatMessage(
            { id: value.final ? "planning.value.isFinal" : "planning.value.canChange" },
            { day: date(new Date(measuredAt)) },
          )}
        </p>
      </div>
      <Periods value={value} />
    </>
  );
}

function Figure({ term, children }: { term: string; children: ReactNode }) {
  return (
    <div className="flex flex-col gap-1 rounded-control border border-line-subtle bg-surface p-3">
      <dt className="text-fg-muted">{term}</dt>
      <dd className="text-lg font-semibold tabular-nums">{children}</dd>
    </div>
  );
}

function useAmounts() {
  const intl = useIntl();
  const { number } = useFormat();
  const units = (value: number, signed: boolean) =>
    number(value, {
      maximumFractionDigits: Math.abs(value) < 100 ? 1 : 0,
      signDisplay: signed ? "exceptZero" : "auto",
    });
  const inUnits = (value: number, signed: boolean) =>
    intl.formatMessage({ id: "planning.value.units" }, { value: units(value, signed) });
  return {
    units,
    /** A part of what was sold, or the units themselves where nothing was. */
    share: ({ percent, units: value }: Share) =>
      percent === null
        ? inUnits(value, false)
        : number(percent / 100, { style: "percent", maximumFractionDigits: 1 }),
    /** What was taken from an error, with its sign. */
    change: ({ percent, units: value }: Share) =>
      percent === null
        ? inUnits(value, true)
        : intl.formatMessage(
            { id: "planning.value.points" },
            { value: number(percent, { maximumFractionDigits: 1, signDisplay: "exceptZero" }) },
          ),
  };
}

const TONES = { closer: "text-success", further: "text-warning", same: "text-fg-muted" };

/** What edits took from the error: the sign and the word tell a gain from a loss, and the colour only repeats it. */
function Effect({ share }: { share: Share }) {
  const intl = useIntl();
  const amounts = useAmounts();
  const direction = directionOf(share);
  return (
    <span className={cx("inline-flex flex-wrap items-baseline gap-x-2", TONES[direction])}>
      <span className="whitespace-nowrap">{amounts.change(share)}</span>{" "}
      <span className="text-sm font-medium">
        {intl.formatMessage({ id: `planning.value.${direction}` })}
      </span>
    </span>
  );
}

const SHOWN = 10;

function Adjusters({ adjusters }: { adjusters: Adjuster[] }) {
  const intl = useIntl();
  const { units } = useAmounts();
  const { me } = useAccount();
  const titleId = useId();
  const [all, setAll] = useState(false);
  const next = useRef<HTMLTableCellElement>(null);
  useEffect(() => {
    if (all) next.current?.focus(); // the button that had the focus is gone
  }, [all]);
  const people = inOrder(adjusters, me.user_id);
  const hasOthers = people.some(({ person }) => person === null);
  const name = ({ person }: Adjuster) => {
    if (person === null) return intl.formatMessage({ id: "planning.value.others" });
    const words = person.email ?? intl.formatMessage({ id: "planning.review.noAddress" });
    return person.user_id === me.user_id
      ? intl.formatMessage({ id: "planning.review.you" }, { name: words })
      : words;
  };
  return (
    <div className="flex flex-col gap-2">
      <h3 id={titleId} className="font-semibold">
        {intl.formatMessage({ id: "planning.value.byWhom" })}
      </h3>
      <p className="text-fg-muted">
        {intl.formatMessage({ id: "planning.value.noJudgement" })}
        {hasOthers && ` ${intl.formatMessage({ id: "planning.value.whoSees" })}`}
      </p>
      <table className="w-full text-sm" aria-labelledby={titleId}>
        <thead className="text-left text-fg-muted">
          <tr>
            <th scope="col" className="pr-3">
              {intl.formatMessage({ id: "planning.value.who" })}
            </th>
            <th scope="col" className="pr-3">
              {intl.formatMessage({ id: "planning.value.effect" })}
            </th>
            <th scope="col" className="text-right">
              {intl.formatMessage({ id: "planning.value.inUnits" })}
            </th>
          </tr>
        </thead>
        <tbody>
          {people.slice(0, all ? undefined : SHOWN).map((one, place) => (
            <tr key={one.person?.user_id ?? ""} className="border-t border-line-subtle">
              <th
                ref={place === SHOWN ? next : undefined}
                tabIndex={place === SHOWN ? -1 : undefined}
                scope="row"
                className="py-2 pr-3 text-left font-normal wrap-anywhere focus:outline-none"
              >
                {name(one)}
              </th>
              <td className="py-2 pr-3 tabular-nums">
                <Effect share={one.added} />
              </td>
              <td className="py-2 text-right tabular-nums">{units(one.added.units, true)}</td>
            </tr>
          ))}
        </tbody>
      </table>
      {!all && people.length > SHOWN && (
        <Button
          size="sm"
          variant="secondary"
          className="self-start"
          onClick={() => {
            setAll(true);
          }}
        >
          {intl.formatMessage({ id: "planning.value.all" }, { count: people.length })}
        </Button>
      )}
    </div>
  );
}

function Periods({ value }: { value: ValueAdded }) {
  const intl = useIntl();
  const { number, day } = useFormat();
  const amounts = useAmounts();
  const { periods, sold, compared, missing, censored, forecast_error, plan_error, added } = value;
  const heads = [
    "planning.value.sold",
    "planning.value.forecastError",
    "planning.value.planError",
    "planning.value.added",
    "planning.value.seriesCompared",
    "data.value.missing",
    "data.value.censored",
  ] as const;
  const count = (counts: number[], place: number) => number(counts[place] ?? 0);
  return (
    <details>
      <summary className="cursor-pointer">
        {intl.formatMessage({ id: "planning.value.byPeriod" })}
      </summary>
      {/* Focusable, so that a keyboard can scroll it. */}
      <div
        role="group"
        aria-label={intl.formatMessage({ id: "planning.value.byPeriod" })}
        // eslint-disable-next-line jsx-a11y/no-noninteractive-tabindex
        tabIndex={0}
        className={cx("mt-2 overflow-x-auto", focusRing)}
      >
        <table className="w-full text-sm">
          <thead className="text-fg-muted">
            <tr>
              <th scope="col" className="pr-3 text-left">
                {intl.formatMessage({ id: "planning.value.period" })}
              </th>
              {heads.map((id) => (
                <th key={id} scope="col" className="pl-3 text-right">
                  {intl.formatMessage({ id })}
                </th>
              ))}
            </tr>
          </thead>
          <tbody>
            {periods.map((period, place) => {
              const [before, after, change] = [forecast_error, plan_error, added].map(
                (error) => error?.by_period[place],
              );
              const isCompared = (compared[place] ?? 0) > 0;
              return (
                <tr key={period} className="border-t border-line-subtle tabular-nums">
                  <th scope="row" className="py-2 pr-3 text-left font-normal">
                    {day(period)}
                  </th>
                  <td className="pl-3 text-right">
                    {isCompared ? amounts.units(sold[place] ?? 0, false) : "–"}
                  </td>
                  <td className="pl-3 text-right">
                    {isCompared && before ? amounts.share(before) : "–"}
                  </td>
                  <td className="pl-3 text-right">
                    {isCompared && after ? amounts.share(after) : "–"}
                  </td>
                  <td className="pl-3 text-right">
                    {isCompared && change ? amounts.change(change) : "–"}
                  </td>
                  <td className="pl-3 text-right">{count(compared, place)}</td>
                  <td className="pl-3 text-right">{count(missing, place)}</td>
                  <td className="pl-3 text-right">{count(censored, place)}</td>
                </tr>
              );
            })}
          </tbody>
        </table>
      </div>
    </details>
  );
}
