/** The numbers of a forecast and of a plan, which version 3 of the approved list added (issue 596): one series with its
 * history, forecast and range, and the rows of a plan. Quantities, and no money. Nothing is read before somebody asks. */
import { useState, type ReactNode } from "react";
import { useIntl } from "react-intl";
import { Button, TextField } from "@horizon/web-kit/design-system";
import { Failure, MoreButton, useFormat, useLoad, usePages } from "@horizon/web-kit/lib";

import type { MessageId } from "../../i18n/locales";
import { useConsole } from "../../auth/SignIn";
import {
  CODES,
  findSeries,
  lookAtPlanNumbers,
  lookAtSeries,
  supportError,
  type SupportCodes,
} from "./api";
import { Time, useRefusal, type SectionProps } from "./parts";

type LookProps = Omit<SectionProps, "covers">;

const NO_CODES: SupportCodes = {
  item_code: "",
  location_code: "",
  customer_code: "",
  channel_code: "",
  demand_type: "",
};

const codeName = (code: (typeof CODES)[number]): MessageId => `support.code.${code}`;

const useAmount = () => {
  const { number } = useFormat();
  return (value: number | null) =>
    value === null ? "—" : number(value, { maximumFractionDigits: 2 });
};

/** Finds one series of a run by its codes, and shows it. */
export function RunNumbers({ access, onRefused, runId }: LookProps & { runId: string }) {
  const intl = useIntl();
  const [codes, setCodes] = useState(NO_CODES);
  const [asked, setAsked] = useState<{ codes: SupportCodes; round: number }>();
  const send = () => {
    if (codes.item_code !== "")
      setAsked((before) => ({ codes, round: (before === undefined ? 0 : before.round) + 1 }));
  };
  return (
    <section className="flex flex-col gap-3">
      <form
        className="flex flex-col items-start gap-3"
        onSubmit={(event) => {
          event.preventDefault();
          send();
        }}
      >
        <p>{intl.formatMessage({ id: "support.numbers.findHint" })}</p>
        <div className="flex flex-wrap gap-3">
          {CODES.map((one) => (
            <TextField
              key={one}
              label={intl.formatMessage({ id: codeName(one) })}
              required={one === "item_code"}
              maxLength={256}
              autoComplete="off"
              value={codes[one]}
              onChange={(event) => {
                setCodes({ ...codes, [one]: event.target.value });
              }}
            />
          ))}
        </div>
        <Button type="submit" variant="secondary">
          {intl.formatMessage({ id: "support.numbers.find" })}
        </Button>
      </form>
      {asked !== undefined && (
        <Found
          key={asked.round}
          access={access}
          onRefused={onRefused}
          runId={runId}
          codes={asked.codes}
        />
      )}
    </section>
  );
}

function Found({
  access,
  onRefused,
  runId,
  codes,
}: LookProps & { runId: string; codes: SupportCodes }) {
  const intl = useIntl();
  const { api } = useConsole();
  const [round, setRound] = useState(0);
  const found = useLoad(() => findSeries(api, access, runId, codes), `${runId} ${String(round)}`);
  useRefusal(found.kind === "failed" ? found.code : undefined, onRefused);
  if (found.kind === "loading") return <Loading />;
  if (found.kind === "failed")
    return (
      <Failure
        code={found.code}
        message={supportError}
        onRetry={() => {
          setRound((before) => before + 1);
        }}
      />
    );
  const { series_id: series, loaded_at: loaded, pruned_at: pruned, keys } = found.value;
  if (pruned !== null)
    return (
      <Said id="support.numbers.pruned">
        <Time at={pruned} />
      </Said>
    );
  if (loaded === null) return <Said id="support.numbers.runNotLoaded" />;
  if (series === null) {
    const names = CODES.filter((one) => keys.includes(one)).map((one) =>
      intl.formatMessage({ id: codeName(one) }),
    );
    return (
      <p role="status">
        {intl.formatMessage({ id: "support.numbers.noSeries" }, { codes: names.join(", ") })}
      </p>
    );
  }
  return <SeriesNumbers access={access} onRefused={onRefused} runId={runId} seriesId={series} />;
}

function Loading() {
  const intl = useIntl();
  return <p role="status">{intl.formatMessage({ id: "common.loading" })}</p>;
}

function Said({ id, children }: { id: MessageId; children?: ReactNode }) {
  const intl = useIntl();
  return (
    <p role="status">
      {intl.formatMessage({ id })} {children}
    </p>
  );
}

/** One series, the newest period first: its forecast with the range, and the history a page at a time. */
function SeriesNumbers({
  access,
  onRefused,
  runId,
  seriesId,
}: LookProps & { runId: string; seriesId: string }) {
  const intl = useIntl();
  const { api } = useConsole();
  const { day } = useFormat();
  const amount = useAmount();
  const [round, setRound] = useState(0);
  const pages = usePages(
    async (before) => {
      const page = await lookAtSeries(api, access, runId, seriesId, before);
      return { items: [page], next_cursor: page.older_before };
    },
    `${runId} ${seriesId} ${String(round)}`,
  );
  useRefusal(pages.code, onRefused);
  const [first] = pages.items;
  if (pages.state === "loading") return <Loading />;
  if (first === undefined)
    return (
      <Failure
        code={pages.code ?? "unexpected"}
        message={supportError}
        onRetry={() => {
          setRound((before) => before + 1);
        }}
      />
    );
  const levels = first.forecast[0]?.quantiles.map((one) => one.level) ?? [];
  const history = pages.items.flatMap((page) => [...page.history].reverse());
  const codes = CODES.map((one) => first.codes?.[one] ?? "").filter((one) => one !== "");
  return (
    <div className="flex flex-col gap-3">
      <div className="max-h-96 overflow-auto">
        <table className="text-sm">
          <caption className="py-2 text-left font-medium">
            {codes.join(" · ")} ({first.model})
          </caption>
          <thead className="text-left text-fg-muted">
            <tr>
              <Head id="support.numbers.period" />
              <Head id="support.numbers.quantity" />
              <Head id="support.numbers.forecast" />
              {levels.map((level) => (
                <th key={level} scope="col" className="py-1 pr-4 text-right">
                  P{intl.formatNumber(level * 100, { maximumFractionDigits: 1 })}
                </th>
              ))}
            </tr>
          </thead>
          <tbody>
            {[...first.forecast].reverse().map((one) => (
              <Period
                key={one.period_start}
                name={day(one.period_start)}
                cells={["", amount(one.forecast), ...one.quantiles.map((q) => amount(q.value))]}
              />
            ))}
            {history.map((one) => (
              <Period
                key={one.period_start}
                name={day(one.period_start)}
                cells={[amount(one.quantity), "", ...levels.map(() => "")]}
              />
            ))}
          </tbody>
        </table>
      </div>
      <MoreButton pages={pages} message={supportError} />
    </div>
  );
}

function Head({ id }: { id: MessageId }) {
  const intl = useIntl();
  return (
    <th scope="col" className="py-1 pr-4 text-right first:text-left">
      {intl.formatMessage({ id })}
    </th>
  );
}

function Period({ name, cells }: { name: string; cells: readonly string[] }) {
  return (
    <tr className="border-t border-line-subtle">
      <th scope="row" className="py-1 pr-4 text-left font-normal">
        {name}
      </th>
      {cells.map((cell, place) => (
        <td key={place} className="py-1 pr-4 text-right tabular-nums">
          {cell}
        </td>
      ))}
    </tr>
  );
}

interface Wanted {
  item: string;
  only: boolean; // that item, or the ones after it too
}

/** The rows of a plan, one series after the other by their codes. */
export function PlanNumbers({
  access,
  onRefused,
  versionId,
  runId,
}: LookProps & { versionId: string; runId: string }) {
  const intl = useIntl();
  const { api } = useConsole();
  const { day } = useFormat();
  const amount = useAmount();
  const [typed, setTyped] = useState("");
  const [wanted, setWanted] = useState<Wanted>({ item: "", only: false });
  const [round, setRound] = useState(0);
  const [opened, setOpened] = useState<string>();
  const pages = usePages(
    async (cursor) => {
      const page = await lookAtPlanNumbers(api, access, versionId, wanted, cursor);
      return { items: [page], next_cursor: page.next_cursor };
    },
    `${versionId} ${wanted.item} ${String(wanted.only)} ${String(round)}`,
  );
  useRefusal(pages.code, onRefused);
  const look = (only: boolean) => {
    setOpened(undefined);
    setWanted({ item: typed.trim(), only: only && typed.trim() !== "" });
  };
  const about = pages.items.at(-1);
  const periods = about?.periods ?? [];
  const rows = pages.items.flatMap((page) => page.items);
  return (
    <section className="flex flex-col gap-3">
      <form
        className="flex flex-wrap items-end gap-3"
        onSubmit={(event) => {
          event.preventDefault();
          look(true);
        }}
      >
        <TextField
          label={intl.formatMessage({ id: "support.code.item_code" })}
          maxLength={256}
          autoComplete="off"
          value={typed}
          onChange={(event) => {
            setTyped(event.target.value);
          }}
        />
        <Button type="submit" variant="secondary">
          {intl.formatMessage({ id: "support.numbers.onlyItem" })}
        </Button>
        <Button
          variant="secondary"
          onClick={() => {
            look(false);
          }}
        >
          {intl.formatMessage({ id: "support.numbers.fromItem" })}
        </Button>
      </form>
      {pages.state === "loading" && <Loading />}
      {pages.state === "failed" && (
        <Failure
          code={pages.code ?? "unexpected"}
          message={supportError}
          onRetry={() => {
            setRound((before) => before + 1);
          }}
        />
      )}
      {pages.state === "ready" && about !== undefined && about.loaded_at === null && (
        <Said id="support.numbers.planNotLoaded">
          {about.failure_code !== null && (
            <>
              {intl.formatMessage({ id: "support.numbers.lastFailure" })}{" "}
              <Time at={about.failed_at} /> ({about.failure_code})
            </>
          )}
        </Said>
      )}
      {pages.state === "ready" && about?.pending === true && <Said id="support.numbers.pending" />}
      {pages.state === "ready" && about?.loaded_at != null && rows.length === 0 && (
        <Said id="support.empty" />
      )}
      {rows.length > 0 && (
        <>
          <div className="overflow-x-auto">
            <table className="text-sm">
              <thead className="text-left text-fg-muted">
                <tr>
                  {CODES.map((one) => (
                    <th key={one} scope="col" className="py-1 pr-4">
                      {intl.formatMessage({ id: codeName(one) })}
                    </th>
                  ))}
                  <th scope="col" className="py-1 pr-4">
                    {intl.formatMessage({ id: "support.numbers.value" })}
                  </th>
                  {periods.map((one) => (
                    <th key={one} scope="col" className="py-1 pr-4 text-right">
                      {day(one)}
                    </th>
                  ))}
                  <th scope="col" className="py-1">
                    {intl.formatMessage({ id: "support.column.more" })}
                  </th>
                </tr>
              </thead>
              {rows.map((row) => (
                <tbody key={row.series_id} className="border-t border-line-subtle align-top">
                  {(["forecast", "plan"] as const).map((value) => (
                    <tr key={value}>
                      {value === "forecast" &&
                        CODES.map((one) => (
                          <td key={one} rowSpan={2} className="py-1 pr-4 wrap-anywhere">
                            {row.codes[one] || "—"}
                          </td>
                        ))}
                      <th scope="row" className="py-1 pr-4 text-left font-normal">
                        {intl.formatMessage({ id: `support.numbers.${value}` })}
                      </th>
                      {row[value].map((amounted, place) => (
                        <td key={place} className="py-1 pr-4 text-right tabular-nums">
                          {amount(amounted)}
                        </td>
                      ))}
                      {value === "forecast" && (
                        <td rowSpan={2} className="py-1">
                          <Button
                            size="sm"
                            variant="secondary"
                            aria-expanded={opened === row.series_id}
                            onClick={() => {
                              setOpened((before) =>
                                before === row.series_id ? undefined : row.series_id,
                              );
                            }}
                          >
                            {intl.formatMessage({ id: "support.numbers.series" })}
                          </Button>
                        </td>
                      )}
                    </tr>
                  ))}
                  {opened === row.series_id && (
                    <tr>
                      <td colSpan={CODES.length + periods.length + 2} className="py-3">
                        <SeriesNumbers
                          access={access}
                          onRefused={onRefused}
                          runId={runId}
                          seriesId={row.series_id}
                        />
                      </td>
                    </tr>
                  )}
                </tbody>
              ))}
            </table>
          </div>
          <MoreButton pages={pages} message={supportError} />
        </>
      )}
    </section>
  );
}
