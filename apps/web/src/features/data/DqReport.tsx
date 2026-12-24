import { Link } from "@tanstack/react-router";
import { useState } from "react";
import { useIntl } from "react-intl";

import { Badge, Card, type BadgeTone } from "../../design-system";
import { useFormat } from "../../lib/format";
import { useLoad } from "../../lib/useLoad";
import { usePages } from "../../lib/usePages";
import {
  getDqReport,
  listDqSeries,
  type Batch,
  type DqReport as Report,
  type Finding,
  type SeriesCounts,
} from "./api";
import { CodesTable } from "./CodesTable";
import { Failure } from "../../lib/Failure";
import { columnName, lineList, ruleMessage, errorMessage } from "./messages";
import { MoreButton } from "../../lib/MoreButton";

const TONES: Record<Finding["severity"], BadgeTone> = {
  blocking: "danger",
  warning: "warning",
  info: "neutral",
};
const SEVERITIES = ["blocking", "warning", "info"] as const;
const TOTALS = [
  "series",
  "series_with_gaps",
  "periods",
  "observed",
  "zeros",
  "censored",
  "missing",
] as const;
const COUNTS = ["periods", "missing", "longest_gap", "zeros", "censored"] as const;

/** Rules whose count is not a number of rows to look at: their message carries it. */
const COUNTED = new Set(["gaps", "stale_data", "volume_anomaly"]);

/** What the quality check found in a batch. It is stored with the verdict, so a checked batch's never changes. */
export function DqReport({ batch }: { batch: Batch }) {
  const intl = useIntl();
  const [attempt, setAttempt] = useState(0);
  const report = useLoad(() => getDqReport(batch.id), `${batch.id}/${String(attempt)}`);
  const failed = batch.status === "failed";
  if (report.kind === "loading")
    return failed ? null : <p role="status">{intl.formatMessage({ id: "common.loading" })}</p>;
  if (report.kind === "failed") {
    if (failed && report.code === "dq_report_not_found") return null; // it failed before the check
    return (
      <Failure
        message={errorMessage}
        code={report.code}
        onRetry={() => {
          setAttempt((before) => before + 1);
        }}
      />
    );
  }
  const { findings, totals, series_listed: listed } = report.value;
  const browsable = batch.status === "committed" && batch.dataset === "demand_history";
  return (
    <>
      <Card
        title={intl.formatMessage({ id: "data.report.title" })}
        actions={
          browsable && (
            <Link
              to="/data"
              search={{ snapshot: batch.snapshot_id ?? undefined }}
              className="text-sm text-accent underline"
            >
              {intl.formatMessage({ id: "data.report.browse" })}
            </Link>
          )
        }
      >
        <Findings findings={findings} />
      </Card>
      {totals !== null && <Totals totals={totals} />}
      {totals !== null && totals.missing > 0 && listed > 0 && (
        <Series batchId={batch.id} listed={listed} total={totals.series} />
      )}
    </>
  );
}

function Findings({ findings }: { findings: Finding[] }) {
  const intl = useIntl();
  if (findings.length === 0) return <p>{intl.formatMessage({ id: "data.report.clean" })}</p>;
  const sorted = SEVERITIES.flatMap((one) => findings.filter(({ severity }) => severity === one));
  return (
    <>
      <ul className="flex flex-col gap-3">
        {sorted.map((finding) => (
          <li
            key={`${finding.rule}/${finding.column ?? ""}`}
            className="flex flex-wrap items-baseline gap-2"
          >
            <Badge tone={TONES[finding.severity]}>
              {intl.formatMessage({ id: `data.report.severity.${finding.severity}` })}
            </Badge>
            <span>
              {intl.formatMessage(
                { id: ruleMessage(finding.rule) },
                {
                  column: finding.column === null ? "" : columnName(intl, finding.column),
                  count: finding.count,
                },
              )}{" "}
              {where(finding)}
            </span>
          </li>
        ))}
      </ul>
      {findings.some(({ first_rows }) => first_rows.length > 0) && (
        <p className="mt-3 text-fg-muted">{intl.formatMessage({ id: "data.upload.lines" })}</p>
      )}
    </>
  );

  function where({ rule, count, first_rows: first }: Finding): string {
    if (rule === "distribution_shift")
      // its count is periods: these are the first rows of each
      return intl.formatMessage(
        { id: "data.report.from" },
        { count, lines: lineList(intl, first, count) },
      );
    if (COUNTED.has(rule)) return "";
    if (first.length === 0) return intl.formatMessage({ id: "data.report.rows" }, { rows: count });
    return intl.formatMessage(
      { id: "data.report.where" },
      { rows: count, lines: lineList(intl, first, count) },
    );
  }
}

function Totals({ totals }: { totals: NonNullable<Report["totals"]> }) {
  const intl = useIntl();
  const { number } = useFormat();
  return (
    <Card title={intl.formatMessage({ id: "data.report.totals" })}>
      <dl className="grid grid-cols-2 gap-3 md:grid-cols-4">
        {TOTALS.map((name) => (
          <div key={name}>
            <dt className="text-fg-muted">{intl.formatMessage({ id: `data.count.${name}` })}</dt>
            <dd className="text-lg font-semibold tabular-nums">{number(totals[name])}</dd>
          </div>
        ))}
      </dl>
    </Card>
  );
}

function Series({ batchId, listed, total }: { batchId: string; listed: number; total: number }) {
  const intl = useIntl();
  const { day, number } = useFormat();
  const [attempt, setAttempt] = useState(0);
  const series = usePages(
    (cursor) => listDqSeries(batchId, cursor),
    `${batchId}/${String(attempt)}`,
  );
  const title = intl.formatMessage({ id: "data.report.series" });
  const period = (name: "first_period" | "last_period") => ({
    name: intl.formatMessage({ id: `data.count.${name}` }),
    cell: (row: SeriesCounts) => day(row[name]),
  });
  return (
    <Card title={title}>
      <p className="mb-3 text-fg-muted">
        {intl.formatMessage(
          { id: "data.report.seriesListed" },
          { listed: number(listed), total: number(total) },
        )}
      </p>
      {series.state === "loading" && (
        <p role="status">{intl.formatMessage({ id: "common.loading" })}</p>
      )}
      {series.items.length > 0 && (
        <CodesTable
          label={title}
          rows={series.items}
          rowKey={(row) => JSON.stringify(row.keys)}
          columns={[
            period("first_period"),
            period("last_period"),
            ...COUNTS.map((name) => ({
              name: intl.formatMessage({ id: `data.count.${name}` }),
              numeric: true,
              cell: (row: SeriesCounts) => number(row[name]),
            })),
          ]}
        />
      )}
      {series.state === "failed" && (
        <Failure
          message={errorMessage}
          code={series.code ?? "unexpected"}
          onRetry={() => {
            setAttempt((before) => before + 1);
          }}
        />
      )}
      <MoreButton message={errorMessage} pages={series} />
    </Card>
  );
}
