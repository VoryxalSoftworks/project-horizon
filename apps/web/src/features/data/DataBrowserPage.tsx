import { Link } from "@tanstack/react-router";
import { useEffect, useState } from "react";
import { useIntl } from "react-intl";

import { Button, Card, TextField } from "../../design-system";
import type { MessageId } from "../../i18n/locales";
import { useFormat } from "../../lib/format";
import { useLoad } from "../../lib/useLoad";
import { usePages } from "../../lib/usePages";
import { listGrains, listRows, type DemandRow, type GrainReadiness } from "./api";
import { CodesTable } from "./CodesTable";
import { Failure } from "../../lib/Failure";
import { columnName, partName, valueName, errorMessage } from "./messages";
import { MoreButton } from "../../lib/MoreButton";
import { SelectField } from "../../lib/SelectField";

/** How long the search waits after the last key before it asks the API. */
export const SEARCH_DELAY_MS = 300;

/** The validated demand history: how ready it is for forecasting, and its rows, for the grain chosen. It opens at the
 * grain of `snapshot`, when the address names one. */
export function DataBrowserPage({ snapshot }: { snapshot?: string }) {
  const intl = useIntl();
  const [attempt, setAttempt] = useState(0);
  const grains = useLoad(listGrains, String(attempt));
  const reload = () => {
    setAttempt((before) => before + 1);
  };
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
        <p role="status">{intl.formatMessage({ id: "common.loading" })}</p>
      )}
      {grains.kind === "failed" && (
        <Failure message={errorMessage} code={grains.code} onRetry={reload} />
      )}
      {grains.kind === "ready" &&
        (grains.value.length === 0 ? (
          <Notice id="data.browser.empty" onRefresh={reload} />
        ) : (
          <Browser grains={grains.value} snapshot={snapshot} onReload={reload} />
        ))}
    </div>
  );
}

function Notice({ id, onRefresh }: { id: MessageId; onRefresh: () => void }) {
  const intl = useIntl();
  return (
    <div className="flex flex-col items-start gap-3">
      <p>{intl.formatMessage({ id })}</p>
      <Button size="sm" variant="secondary" onClick={onRefresh}>
        {intl.formatMessage({ id: "data.upload.refresh" })}
      </Button>
    </div>
  );
}

interface BrowserProps {
  grains: GrainReadiness[];
  snapshot: string | undefined;
  onReload: () => void;
}

function Browser({ grains, snapshot, onReload }: BrowserProps) {
  const intl = useIntl();
  const wanted = grains.find((one) => one.snapshot_id === snapshot);
  const [chosen, setChosen] = useState(wanted?.snapshot_id);
  const grain = grains.find((one) => one.snapshot_id === chosen) ?? grains[0];
  if (grain === undefined) return null;
  return (
    <>
      {snapshot !== undefined && wanted === undefined && (
        <Notice id="data.browser.notListed" onRefresh={onReload} />
      )}
      {grains.length > 1 && (
        <SelectField
          label={intl.formatMessage({ id: "data.browser.grain" })}
          value={grain.snapshot_id}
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
      <Rows key={grain.snapshot_id} snapshotId={grain.snapshot_id} onGone={onReload} />
    </>
  );
}

function Readiness({ grain }: { grain: GrainReadiness }) {
  const intl = useIntl();
  const { day, number } = useFormat();
  const facts = [
    ...grain.parts.map(({ name, value, weight }) => ({
      name: partName(intl, name),
      value:
        value === null
          ? intl.formatMessage({ id: "data.readiness.unmeasured" })
          : intl.formatMessage(
              { id: "data.readiness.points" },
              { points: number(Math.round(value * weight)), weight },
            ),
    })),
    { name: intl.formatMessage({ id: "data.readiness.series" }), value: number(grain.series) },
    {
      name: intl.formatMessage({ id: "data.readiness.missing" }),
      value: intl.formatMessage(
        { id: "data.readiness.missingValue" },
        { missing: number(grain.missing), periods: number(grain.periods) },
      ),
    },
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

/** The answers for a snapshot whose rows are not there: a newer one may have taken its place. */
const GONE = new Set(["snapshot_not_projected", "demand_snapshot_not_found"]);

function Rows({ snapshotId, onGone }: { snapshotId: string; onGone: () => void }) {
  const intl = useIntl();
  const { day, number } = useFormat();
  const [search, setSearch] = useState("");
  const [attempt, setAttempt] = useState(0);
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
      // As sent, but for the noise of binary fractions: a small quantity must not look like a zero.
      return value === null ? "–" : number(value, { maximumSignificantDigits: 15 });
    },
  });
  const gone = rows.code !== undefined && GONE.has(rows.code);
  return (
    <Card title={title}>
      <SearchField onSearch={setSearch} />
      {rows.state === "loading" && (
        <p role="status">{intl.formatMessage({ id: "common.loading" })}</p>
      )}
      {rows.state === "ready" && rows.items.length === 0 && (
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
      <MoreButton message={errorMessage} pages={rows} />
      {rows.state === "ready" && gone && (
        <Button size="sm" variant="secondary" className="mt-3" onClick={onGone}>
          {intl.formatMessage({ id: "data.upload.refresh" })}
        </Button>
      )}
      {rows.state === "failed" && (
        <Failure
          message={errorMessage}
          code={rows.code ?? "unexpected"}
          onRetry={() => {
            if (gone) onGone();
            else setAttempt((before) => before + 1);
          }}
        />
      )}
    </Card>
  );
}

/** Apart from the rows, so that a key typed does not draw them all again. */
function SearchField({ onSearch }: { onSearch: (search: string) => void }) {
  const intl = useIntl();
  const [typed, setTyped] = useState("");
  useEffect(() => {
    const timer = setTimeout(() => {
      onSearch(typed.trim());
    }, SEARCH_DELAY_MS);
    return () => {
      clearTimeout(timer);
    };
  }, [typed, onSearch]);
  return (
    <TextField
      label={intl.formatMessage({ id: "data.browser.search" })}
      value={typed}
      maxLength={64}
      className="mb-3 max-w-sm"
      onChange={(event) => {
        setTyped(event.target.value);
      }}
    />
  );
}
