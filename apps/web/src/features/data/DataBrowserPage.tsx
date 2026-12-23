import { Link } from "@tanstack/react-router";
import { useEffect, useState } from "react";
import { useIntl } from "react-intl";

import { Button, Card, TextField } from "../../design-system";
import { useFormat } from "../../lib/format";
import { useLoad } from "../../lib/useLoad";
import { usePages } from "../../lib/usePages";
import { listGrains, listRows, type DemandRow, type GrainReadiness } from "./api";
import { CodesTable } from "./CodesTable";
import { columnName, errorMessage, partName, valueName } from "./messages";
import { SelectField } from "./SelectField";

/** How long the search waits after the last key before it asks the API. */
export const SEARCH_DELAY_MS = 300;

/** The validated demand history: how ready it is for forecasting, and its rows, for the grain chosen. */
export function DataBrowserPage() {
  const intl = useIntl();
  const grains = useLoad(listGrains, "grains");
  return (
    <div className="flex max-w-6xl flex-col gap-4">
      <div className="flex flex-wrap items-center justify-between gap-3">
        <h1 className="text-2xl font-semibold">
          {intl.formatMessage({ id: "data.browser.title" })}
        </h1>
        <Button asChild variant="secondary">
          <Link to="/data/uploads">{intl.formatMessage({ id: "data.browser.uploads" })}</Link>
        </Button>
      </div>
      {grains.kind === "loading" && (
        <p role="status">{intl.formatMessage({ id: "data.loading" })}</p>
      )}
      {grains.kind === "failed" && (
        <p role="alert">{intl.formatMessage({ id: errorMessage(grains.code) })}</p>
      )}
      {grains.kind === "ready" &&
        (grains.value.length === 0 ? (
          <p>{intl.formatMessage({ id: "data.browser.empty" })}</p>
        ) : (
          <Browser grains={grains.value} />
        ))}
    </div>
  );
}

function Browser({ grains }: { grains: GrainReadiness[] }) {
  const intl = useIntl();
  const [chosen, setChosen] = useState(grains[0]?.snapshot_id ?? "");
  const grain = grains.find((one) => one.snapshot_id === chosen);
  if (grain === undefined) return null;
  return (
    <>
      {grains.length > 1 && (
        <SelectField
          label={intl.formatMessage({ id: "data.browser.grain" })}
          value={chosen}
          onChange={setChosen}
        >
          {grains.map((one) => (
            <option key={one.snapshot_id} value={one.snapshot_id}>
              {intl.formatMessage(
                { id: "data.grain.name" },
                {
                  bucket: one.grain.bucket,
                  keys: intl.formatList(one.grain.keys.map((key) => columnName(intl, key))),
                },
              )}
            </option>
          ))}
        </SelectField>
      )}
      <Readiness grain={grain} />
      <Rows key={grain.snapshot_id} snapshotId={grain.snapshot_id} />
    </>
  );
}

function Readiness({ grain }: { grain: GrainReadiness }) {
  const intl = useIntl();
  const { day, number } = useFormat();
  const facts = [
    ...grain.parts.map(({ name, value }) => ({
      name: partName(intl, name),
      value:
        value === null
          ? intl.formatMessage({ id: "data.readiness.unmeasured" })
          : number(value, { style: "percent" }),
    })),
    { name: intl.formatMessage({ id: "data.readiness.series" }), value: number(grain.series) },
  ];
  if (grain.first_period !== null && grain.last_period !== null)
    facts.push({
      name: intl.formatMessage({ id: "data.readiness.range" }),
      value: intl.formatMessage(
        { id: "data.readiness.rangeValue" },
        { first: day(grain.first_period), last: day(grain.last_period) },
      ),
    });
  return (
    <Card title={intl.formatMessage({ id: "data.readiness.title" })}>
      <p className="mb-3 text-lg font-semibold">
        {grain.score === null
          ? intl.formatMessage({ id: "data.readiness.noScore" })
          : intl.formatMessage({ id: "data.readiness.score" }, { score: grain.score })}
      </p>
      <dl className="grid grid-cols-2 gap-3 md:grid-cols-3">
        {facts.map(({ name, value }) => (
          <div key={name}>
            <dt className="text-fg-muted">{name}</dt>
            <dd className="font-medium tabular-nums">{value}</dd>
          </div>
        ))}
      </dl>
    </Card>
  );
}

function Rows({ snapshotId }: { snapshotId: string }) {
  const intl = useIntl();
  const { day, number } = useFormat();
  const [typed, setTyped] = useState("");
  const [search, setSearch] = useState("");
  const [attempt, setAttempt] = useState(0);
  useEffect(() => {
    const timer = setTimeout(() => {
      setSearch(typed.trim());
    }, SEARCH_DELAY_MS);
    return () => {
      clearTimeout(timer);
    };
  }, [typed]);
  const rows = usePages(
    (cursor) => listRows(snapshotId, search, cursor),
    JSON.stringify([snapshotId, search, attempt]),
  );
  const title = intl.formatMessage({ id: "data.browser.rows" });
  const amount = (name: "quantity" | "value") => ({
    name: columnName(intl, name),
    numeric: true,
    cell: (row: DemandRow) => {
      const value = row[name];
      return value === null ? "–" : number(value);
    },
  });
  return (
    <Card title={title}>
      <TextField
        label={intl.formatMessage({ id: "data.browser.search" })}
        value={typed}
        maxLength={64}
        className="mb-3 max-w-sm"
        onChange={(event) => {
          setTyped(event.target.value);
        }}
      />
      {rows.state === "loading" && (
        <p role="status">{intl.formatMessage({ id: "data.loading" })}</p>
      )}
      {rows.state === "ready" && rows.items.length === 0 && rows.more === undefined && (
        <p role="status">{intl.formatMessage({ id: "data.browser.none" })}</p>
      )}
      {rows.items.length > 0 && (
        <CodesTable
          label={title}
          rows={rows.items}
          rowKey={(row) => JSON.stringify([row.keys, row.period_start])}
          columns={[
            { name: columnName(intl, "period_start"), cell: (row) => day(row.period_start) },
            amount("quantity"),
            amount("value"),
            {
              name: columnName(intl, "observation_state"),
              cell: (row) => valueName(intl, row.observation_state),
            },
          ]}
        />
      )}
      {rows.code !== undefined && (
        <p role="alert" className="mt-3">
          {intl.formatMessage({ id: errorMessage(rows.code) })}
        </p>
      )}
      {rows.more !== undefined && (
        <Button size="sm" variant="secondary" className="mt-3" onClick={rows.more}>
          {intl.formatMessage({ id: "data.more" })}
        </Button>
      )}
      {rows.state === "failed" && (
        <Button
          size="sm"
          variant="secondary"
          className="mt-3"
          onClick={() => {
            setAttempt((before) => before + 1);
          }}
        >
          {intl.formatMessage({ id: "data.browser.retry" })}
        </Button>
      )}
    </Card>
  );
}
