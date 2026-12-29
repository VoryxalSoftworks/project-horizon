/** Choosing a plan version and what of it goes in a new sheet. */
import { useState } from "react";
import { useIntl, type IntlShape } from "react-intl";
import { Button, Card, SelectField } from "@horizon/web-kit/design-system";
import { Failure, formatters, MoreButton, useLoad, usePages } from "@horizon/web-kit/lib";

import {
  getPlan,
  listPlans,
  readChoices,
  readDemandTypes,
  typesOf,
  type Plan,
} from "../features/planning/api";
import { errorMessage, levelLabel, statusName } from "../features/planning/messages";
import {
  BUCKETS,
  DEMAND_TYPES,
  HIERARCHIES,
  levelName,
  levelsInside,
  rowsOf,
  viewOf,
  type DemandType,
  type Levels,
  type View,
} from "../features/planning/view";
import { describeView } from "./describe";
import { failureOf } from "./failure";
import { readAll, type Rows } from "./reading";
import { codesOf, rowKey, type Snapshot } from "./snapshot";
import { writeSheet } from "./workbook";

export interface ReadPlanProps {
  onWritten: () => void;
  /** Changes are being sent: another sheet now would leave them behind. */
  disabled: boolean;
}

export function ReadPlan({ onWritten, disabled }: ReadPlanProps) {
  const intl = useIntl();
  const [tries, setTries] = useState(0);
  const plans = usePages(listPlans, String(tries));
  const [chosen, setChosen] = useState("");
  return (
    <Card title={intl.formatMessage({ id: "excel.read.title" })}>
      <div className="flex flex-col gap-3">
        {plans.state === "loading" && (
          <p role="status">{intl.formatMessage({ id: "common.loading" })}</p>
        )}
        {plans.state === "failed" && (
          <Failure
            code={plans.code ?? ""}
            message={errorMessage}
            onRetry={() => {
              setTries((before) => before + 1);
            }}
          />
        )}
        {plans.state === "ready" && plans.items.length === 0 && (
          <p>{intl.formatMessage({ id: "planning.plans.empty" })}</p>
        )}
        {plans.items.length > 0 && (
          <SelectField
            label={intl.formatMessage({ id: "excel.read.plan" })}
            value={chosen}
            onChange={setChosen}
          >
            <option value="">{intl.formatMessage({ id: "planning.view.choose" })}</option>
            {plans.items.map((plan) => (
              <option key={plan.id} value={plan.id}>
                {`${planName(intl, plan)} (${statusName(intl, plan.status)})`}
              </option>
            ))}
          </SelectField>
        )}
        <MoreButton pages={plans} message={errorMessage} />
        {chosen !== "" && (
          <WhatToRead key={chosen} planId={chosen} onWritten={onWritten} disabled={disabled} />
        )}
      </div>
    </Card>
  );
}

export function planName(intl: IntlShape, { name, scope, version }: Plan): string {
  const place = intl.formatMessage({ id: "planning.version" }, { scope, version });
  return name === "" ? place : `${name} (${place})`;
}

function WhatToRead({ planId, ...props }: ReadPlanProps & { planId: string }) {
  const intl = useIntl();
  const [tries, setTries] = useState(0);
  const found = useLoad(() => getPlan(planId), `${planId} ${String(tries)}`);
  if (found.kind === "loading")
    return <p role="status">{intl.formatMessage({ id: "common.loading" })}</p>;
  if (found.kind === "failed")
    return (
      <Failure
        code={found.code}
        message={errorMessage}
        onRetry={() => {
          setTries((before) => before + 1);
        }}
      />
    );
  return <Choices {...found.value} {...props} />;
}

function Choices({
  plan,
  levels,
  onWritten,
  disabled,
}: ReadPlanProps & { plan: Plan; levels: Levels }) {
  const intl = useIntl();
  const [types, setTypes] = useState(typesOf(plan));
  const [view, setView] = useState<View>(() => {
    const all = viewOf({}, levels, types);
    return { ...all, rows: all.rows.slice(0, 1) };
  });
  const [level, setLevel] = useState("");
  const [now, setNow] = useState<{ busy: boolean; preparing?: boolean; failed?: string }>({
    busy: false,
  });
  const [outer] = view.rows;
  const every = HIERARCHIES.flatMap((hierarchy) =>
    levels[hierarchy].map(({ level: number }) => ({ hierarchy, level: number })).reverse(),
  );
  const option = (one: (typeof every)[number]) => (
    <option key={levelName(one)} value={levelName(one)}>
      {levelLabel(intl, one, levels)}
    </option>
  );

  const read = async () => {
    setNow({ busy: true });
    try {
      const rows = await readAll(plan.id, view, () => {
        setNow({ busy: true, preparing: true });
      });
      if (rows.paths.length === 0) {
        setNow({ busy: false, failed: intl.formatMessage({ id: "excel.read.empty" }) });
        return;
      }
      const { snapshot, names } = sheetOf(intl, plan, levels, view, rows);
      await writeSheet(snapshot, rows.names, {
        sheet: planName(intl, plan),
        view: describeView(intl, view, levels),
        names,
      });
      setNow({ busy: false });
      onWritten();
    } catch (error) {
      // A plan that was never opened does not say its demand types before it is prepared.
      const found = types === null ? await readDemandTypes(plan.id).catch(() => null) : null;
      if (found !== null && found.length > 1) {
        setTypes(found);
        setView((before) => ({ ...before, type: viewOf({}, levels, found).type }));
        setNow({ busy: false });
      } else setNow({ busy: false, failed: failureOf(intl, error) });
    }
  };

  return (
    <form
      className="flex flex-col gap-3"
      onSubmit={(event) => {
        event.preventDefault();
        void read();
      }}
    >
      <SelectField
        label={intl.formatMessage({ id: "excel.read.rows" })}
        value={outer === undefined ? "" : levelName(outer)}
        onChange={(name) => {
          setView({ ...view, rows: rowsOf(name) });
        }}
      >
        {every.map(option)}
      </SelectField>
      <SelectField
        label={intl.formatMessage({ id: "excel.read.inside" })}
        value={view.rows[1] === undefined ? "" : levelName(view.rows[1])}
        onChange={(name) => {
          setView({ ...view, rows: [...view.rows.slice(0, 1), ...rowsOf(name)] });
        }}
      >
        <option value="">{intl.formatMessage({ id: "excel.read.noInside" })}</option>
        {levelsInside(view.rows.slice(0, 1), levels).map(option)}
      </SelectField>
      <SelectField
        label={intl.formatMessage({ id: "planning.view.filterLevel" })}
        value={level}
        onChange={(name) => {
          setLevel(name);
          setView({ ...view, filters: {} });
        }}
      >
        <option value="">{intl.formatMessage({ id: "excel.read.noFilter" })}</option>
        {every.map(option)}
      </SelectField>
      {level !== "" && (
        <FilterCode
          planId={plan.id}
          level={level}
          type={view.type}
          value={view.filters[level]?.[0] ?? ""}
          onChange={(code) => {
            setView({ ...view, filters: code === "" ? {} : { [level]: [code] } });
          }}
        />
      )}
      <SelectField
        label={intl.formatMessage({ id: "planning.view.bucket" })}
        value={view.bucket ?? ""}
        onChange={(name) => {
          setView({ ...view, bucket: BUCKETS.find((one) => one === name) });
        }}
      >
        {[undefined, ...BUCKETS].map((one) => (
          <option key={one ?? ""} value={one ?? ""}>
            {intl.formatMessage({ id: `planning.bucket.${one ?? "own"}` })}
          </option>
        ))}
      </SelectField>
      {types !== null && types.length > 1 && (
        <SelectField
          label={intl.formatMessage({ id: "planning.demand" })}
          value={view.type ?? ""}
          onChange={(name) => {
            setView({ ...view, type: DEMAND_TYPES.find((one) => one === name) });
          }}
        >
          {DEMAND_TYPES.filter((one) => types.includes(one)).map((one) => (
            <option key={one} value={one}>
              {intl.formatMessage({ id: `data.value.${one}` })}
            </option>
          ))}
        </SelectField>
      )}
      {now.failed !== undefined && <p role="alert">{now.failed}</p>}
      {now.busy && (
        <p role="status">
          {intl.formatMessage({ id: now.preparing ? "excel.preparing" : "excel.read.reading" })}
        </p>
      )}
      <Button
        type="submit"
        disabled={disabled || now.busy || (level !== "" && view.filters[level] === undefined)}
      >
        {intl.formatMessage({ id: "excel.read.do" })}
      </Button>
    </form>
  );
}

function FilterCode({
  planId,
  level,
  type,
  value,
  onChange,
}: {
  planId: string;
  level: string;
  type?: DemandType;
  value: string;
  onChange: (code: string) => void;
}) {
  const intl = useIntl();
  const [tries, setTries] = useState(0);
  const found = useLoad(
    () => readChoices(planId, level, type),
    `${level} ${type ?? ""} ${String(tries)}`,
  );
  if (found.kind === "loading")
    return <p role="status">{intl.formatMessage({ id: "common.loading" })}</p>;
  if (found.kind === "failed")
    return (
      <Failure
        code={found.code}
        message={errorMessage}
        onRetry={() => {
          setTries((before) => before + 1);
        }}
      />
    );
  return (
    <SelectField
      label={intl.formatMessage({ id: "planning.view.filterCode" })}
      value={value}
      onChange={onChange}
    >
      <option value="">{intl.formatMessage({ id: "planning.view.choose" })}</option>
      {found.value.flatMap(({ code, name }) =>
        code === null
          ? []
          : [
              <option key={code} value={code}>
                {name === null ? code : `${code} · ${name}`}
              </option>,
            ],
      )}
    </SelectField>
  );
}

/** What a sheet of these rows says and remembers. */
function sheetOf(
  intl: IntlShape,
  plan: Plan,
  levels: Levels,
  view: View,
  { paths, periods, numbers, seq }: Rows,
): { snapshot: Snapshot; names: string[] } {
  const { day } = formatters(intl);
  const labels = view.rows.map((level) => levelLabel(intl, level, levels));
  // A table has no title twice, whatever the capitals.
  const taken = new Set<string>();
  const once = (title: string): string => {
    if (taken.has(title.toLowerCase())) return once(`${title}*`);
    taken.add(title.toLowerCase());
    return title;
  };
  const codes = labels.map((label) =>
    once(intl.formatMessage({ id: "excel.column.code" }, { label })),
  );
  const names = labels.map((label) =>
    once(intl.formatMessage({ id: "excel.column.name" }, { label })),
  );
  let outside = intl.formatMessage({ id: "planning.outside" });
  const isTwice = () =>
    new Set(paths.map((path) => rowKey(codesOf(path, outside)))).size < paths.length;
  while (isTwice()) outside = `(${outside})`; // something has that for a code
  return {
    names,
    snapshot: {
      planId: plan.id,
      view: { ...view, open: [] },
      outside,
      codes,
      titles: periods.map((period) => once(day(period))),
      periods,
      paths,
      numbers,
      seq,
      held: {},
    },
  };
}
