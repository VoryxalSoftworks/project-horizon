import { Link } from "@tanstack/react-router";
import { useCallback, useEffect, useRef, useState, type ReactNode } from "react";
import { useIntl } from "react-intl";
import { Button, Card } from "@horizon/web-kit/design-system";
import {
  ApiError,
  Failure,
  MoreButton,
  useFormat,
  useLoad,
  usePages,
  type Pages,
} from "@horizon/web-kit/lib";

import { useConsole } from "../../auth/SignIn";
import { known } from "../../i18n/locales";
import {
  endAccess,
  lookAtLoads,
  lookAtQuality,
  lookAtRun,
  lookAtRuns,
  readAccess,
  supportError,
  type AccessKey,
  type SupportAccess,
} from "./api";
import { AccessState } from "./SupportCard";

/** How often the page asks whether the access is still open. That reads nothing of the tenant's. */
export const ASK_MS = 15_000;
/** How long it waits for the answer. After that it cannot tell, and shows nothing. */
export const ANSWER_MS = 10_000;

type State = { access?: SupportAccess; code?: string };
type Section = "runs" | "loads";

const canLook = (access?: SupportAccess) => access?.state === "open" && access.mine;

/** A tenant's forecast runs and data loads, while the access is open. It shows nothing that nobody opened, and clears
 * what it shows once the access is not open, or when it cannot tell. */
export function LookPage(key: AccessKey) {
  const { tenantId, accessId } = key;
  const intl = useIntl();
  const { api } = useConsole();
  const [{ access, code }, setState] = useState<State>({});
  const [section, setSection] = useState<Section>();
  const [ending, setEnding] = useState(false);

  const last = useRef(0); // the newest question: an older one that is answered later says nothing

  /** Shows how the access is now. What was opened goes with an access that is not open, or that cannot be told: it comes
   * back only when somebody opens it again, since that is another entry in the customer's log. */
  const settle = useCallback((next: State) => {
    setState(next);
    if (!canLook(next.access)) setSection(undefined);
  }, []);
  const ask = useCallback(async () => {
    last.current += 1;
    const question = last.current;
    const next = await Promise.race([
      readAccess(api, { tenantId, accessId }).then(
        (found): State => ({ access: found }),
        (error: unknown): State => ({
          code: error instanceof ApiError ? error.code : "unexpected",
        }),
      ),
      new Promise<State>((resolve) => {
        setTimeout(resolve, ANSWER_MS, { code: "unreachable" });
      }),
    ]);
    if (question === last.current) settle(next);
  }, [api, tenantId, accessId, settle]);
  useEffect(() => {
    void ask();
    const timer = setInterval(() => void ask(), ASK_MS);
    return () => {
      last.current += 1;
      clearInterval(timer);
    };
  }, [ask]);

  const askNow = () => void ask();
  const refused = (code: string) => {
    if (code === "tenant_not_active") settle({ code });
    else askNow();
  };
  const end = async () => {
    setEnding(true);
    setSection(undefined); // cleared first, whatever the answer
    try {
      await endAccess(api, { tenantId, accessId });
    } catch {
      // How the access is now says it.
    }
    await ask();
    setEnding(false);
  };

  const back = (
    <Link to="/tenants/$tenantId" params={{ tenantId }} className="text-accent underline">
      {intl.formatMessage({ id: "support.back" })}
    </Link>
  );
  if (access === undefined)
    return (
      <div className="flex flex-col items-start gap-4">
        {back}
        {code === undefined ? (
          <p role="status">{intl.formatMessage({ id: "common.loading" })}</p>
        ) : (
          <Failure code={code} message={supportError} onRetry={askNow} />
        )}
      </div>
    );
  const isOpen = canLook(access);
  return (
    <div className="flex max-w-6xl flex-col gap-4">
      {back}
      <header className="flex flex-col gap-2">
        <div className="flex flex-wrap items-center gap-3">
          <h1 className="text-2xl font-semibold">
            {intl.formatMessage({ id: "support.lookTitle" })}
          </h1>
          <AccessState state={access.state} />
        </div>
        <p className="wrap-anywhere">{access.reason}</p>
      </header>
      {!isOpen && (
        <p role="status" className="font-medium">
          {intl.formatMessage({
            id: access.mine ? "support.notOpen" : "support.error.support_access_not_found",
          })}
        </p>
      )}
      {isOpen && (
        <>
          <p className="font-medium">
            {intl.formatMessage(
              { id: "support.recorded" },
              {
                when: intl.formatDate(access.ends_at ?? undefined, { timeStyle: "short" }),
                reads: access.reads,
                most: access.max_reads,
              },
            )}
          </p>
          <div className="flex flex-wrap gap-3">
            {(["runs", "loads"] as const).map((one) => (
              <Button
                key={one}
                variant={section === one ? "primary" : "secondary"}
                aria-pressed={section === one}
                onClick={() => {
                  setSection(one);
                }}
              >
                {intl.formatMessage({ id: `support.${one}` })}
              </Button>
            ))}
            <Button variant="danger" disabled={ending} onClick={() => void end()}>
              {intl.formatMessage({ id: "support.end" })}
            </Button>
          </div>
          {section === "runs" && <Runs access={{ tenantId, accessId }} onRefused={refused} />}
          {section === "loads" && <Loads access={{ tenantId, accessId }} onRefused={refused} />}
        </>
      )}
    </div>
  );
}

interface SectionProps {
  access: AccessKey;
  /** The service refused a look, with this code: the access may be over. */
  onRefused: (code: string) => void;
}

function useRefusal(code: string | undefined, onRefused: (code: string) => void) {
  useEffect(() => {
    if (code === "support_access_wrong_state" || code === "tenant_not_active") onRefused(code);
    // eslint-disable-next-line react-hooks/exhaustive-deps -- once for each refusal
  }, [code]);
}

function Runs({ access, onRefused }: SectionProps) {
  const intl = useIntl();
  const { api } = useConsole();
  const { day } = useFormat();
  const [round, setRound] = useState(0);
  const [opened, setOpened] = useState<string>();
  const pages = usePages((cursor) => lookAtRuns(api, access, cursor), String(round));
  useRefusal(pages.code, onRefused);
  return (
    <Listed
      title={intl.formatMessage({ id: "support.runs" })}
      columns={["run", "scope", "status", "asOf", "created", "finished", "more"]}
      pages={pages}
      onRetry={() => {
        setRound((before) => before + 1);
      }}
    >
      {pages.items.map((run) => (
        <Row
          key={run.id}
          id={run.id}
          cells={[
            run.scope,
            <Named key="s" prefix="support.status" name={run.status} why={run.error_code} />,
            `${day(run.as_of)}, ${intl.formatMessage({ id: "support.periods" }, { periods: run.horizon })}`,
            <Time key="c" at={run.created_at} />,
            <Time key="f" at={run.finished_at} />,
          ]}
          more="support.settings"
          isOpen={opened === run.id}
          onToggle={() => {
            setOpened((before) => (before === run.id ? undefined : run.id));
          }}
        >
          <Detail load={() => lookAtRun(api, access, run.id)} id={run.id} onRefused={onRefused}>
            {(found) => (
              <dl className="flex flex-col gap-3">
                <Fact name="support.snapshot">{found.snapshot_id}</Fact>
                <Fact name="support.inventory">{found.inventory_snapshot_id ?? "—"}</Fact>
                <Fact name="support.version">{found.code_version}</Fact>
                <Fact name="support.settings">
                  <Json value={found.configuration} />
                </Fact>
              </dl>
            )}
          </Detail>
        </Row>
      ))}
    </Listed>
  );
}

function Loads({ access, onRefused }: SectionProps) {
  const intl = useIntl();
  const { api } = useConsole();
  const { number } = useFormat();
  const [round, setRound] = useState(0);
  const [opened, setOpened] = useState<string>();
  const pages = usePages((cursor) => lookAtLoads(api, access, cursor), String(round));
  useRefusal(pages.code, onRefused);
  return (
    <Listed
      title={intl.formatMessage({ id: "support.loads" })}
      columns={["load", "file", "status", "dataset", "rows", "created", "more"]}
      pages={pages}
      onRetry={() => {
        setRound((before) => before + 1);
      }}
    >
      {pages.items.map((load) => {
        const { batch_id: batch, problems } = load;
        return (
          <Row
            key={load.id}
            id={load.id}
            cells={[
              load.filename,
              <Named
                key="s"
                prefix="support.status"
                name={load.batch_status ?? load.status}
                why={load.rejection}
              />,
              load.dataset ?? "—",
              load.rows === null ? "—" : number(load.rows),
              <Time key="c" at={load.created_at} />,
            ]}
            more="support.quality"
            isOpen={opened === load.id}
            onToggle={
              batch === null
                ? undefined
                : () => {
                    setOpened((before) => (before === load.id ? undefined : load.id));
                  }
            }
          >
            {problems !== null && problems.length > 0 && (
              <dl>
                <Fact name="support.problems">
                  <Json value={problems} />
                </Fact>
              </dl>
            )}
            {batch !== null && (
              <Detail
                load={() => lookAtQuality(api, access, batch)}
                id={batch}
                onRefused={onRefused}
              >
                {(found) => (
                  <dl className="flex flex-col gap-3">
                    <Fact name="support.rows">{number(found.rows)}</Fact>
                    <Fact name="support.grain">
                      <Json value={found.grain} />
                    </Fact>
                    <Fact name="support.findings">
                      <Json value={found.findings} />
                    </Fact>
                    <Fact name="support.totals">
                      <Json value={found.totals} />
                    </Fact>
                  </dl>
                )}
              </Detail>
            )}
          </Row>
        );
      })}
    </Listed>
  );
}

type Column =
  | "run"
  | "load"
  | "scope"
  | "file"
  | "status"
  | "asOf"
  | "dataset"
  | "rows"
  | "created"
  | "finished"
  | "more";

interface ListedProps {
  title: string;
  columns: readonly Column[];
  pages: Pages<unknown>;
  onRetry: () => void;
  children: ReactNode;
}

function Listed({ title, columns, pages, onRetry, children }: ListedProps) {
  const intl = useIntl();
  return (
    <Card title={title}>
      {pages.state === "loading" && (
        <p role="status">{intl.formatMessage({ id: "common.loading" })}</p>
      )}
      {pages.state === "failed" && (
        <Failure code={pages.code ?? "unexpected"} message={supportError} onRetry={onRetry} />
      )}
      {pages.state === "ready" && pages.items.length === 0 && (
        <p>{intl.formatMessage({ id: "support.empty" })}</p>
      )}
      {pages.items.length > 0 && (
        <>
          <div className="overflow-x-auto">
            <table className="w-full text-sm">
              <thead className="text-left text-fg-muted">
                <tr>
                  {columns.map((name) => (
                    <th key={name} scope="col" className="py-2 pr-3">
                      {intl.formatMessage({ id: `support.column.${name}` })}
                    </th>
                  ))}
                </tr>
              </thead>
              <tbody>{children}</tbody>
            </table>
          </div>
          <MoreButton pages={pages} message={supportError} />
        </>
      )}
    </Card>
  );
}

interface RowProps {
  id: string;
  cells: readonly ReactNode[];
  /** What the button shows; without `onToggle` there is nothing to show. */
  more: "support.settings" | "support.quality";
  isOpen: boolean;
  onToggle?: () => void;
  children: ReactNode;
}

function Row({ id, cells, more, isOpen, onToggle, children }: RowProps) {
  const intl = useIntl();
  return (
    <>
      <tr className="border-t border-line-subtle align-top">
        <th scope="row" className="py-2 pr-3 text-left font-mono text-xs font-normal">
          {id}
        </th>
        {cells.map((cell, place) => (
          <td key={place} className="min-w-28 py-2 pr-3 wrap-anywhere">
            {cell}
          </td>
        ))}
        <td className="py-2">
          {onToggle !== undefined && (
            <Button size="sm" variant="secondary" aria-expanded={isOpen} onClick={onToggle}>
              {intl.formatMessage({ id: more })}
            </Button>
          )}
        </td>
      </tr>
      {isOpen && (
        <tr>
          <td colSpan={cells.length + 2} className="py-3">
            {children}
          </td>
        </tr>
      )}
    </>
  );
}

interface DetailProps<T> {
  id: string;
  load: () => Promise<T>;
  onRefused: (code: string) => void;
  children: (found: T) => ReactNode;
}

/** One item, read when it is opened. */
function Detail<T>({ id, load, onRefused, children }: DetailProps<T>) {
  const intl = useIntl();
  const [round, setRound] = useState(0);
  const found = useLoad(load, `${id} ${String(round)}`);
  useRefusal(found.kind === "failed" ? found.code : undefined, onRefused);
  if (found.kind === "loading")
    return <p role="status">{intl.formatMessage({ id: "common.loading" })}</p>;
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
  return children(found.value);
}

function Fact({
  name,
  children,
}: {
  name:
    | "support.snapshot"
    | "support.inventory"
    | "support.version"
    | "support.settings"
    | "support.problems"
    | "support.rows"
    | "support.grain"
    | "support.findings"
    | "support.totals";
  children: ReactNode;
}) {
  const intl = useIntl();
  return (
    <div>
      <dt className="text-fg-muted">{intl.formatMessage({ id: name })}</dt>
      <dd className="wrap-anywhere">{children}</dd>
    </div>
  );
}

/** What the platform's own code wrote, as it is: whoever reads it knows its names. */
function Json({ value }: { value: unknown }) {
  if (value === null) return "—";
  return (
    <pre className="overflow-x-auto text-xs whitespace-pre-wrap">
      {JSON.stringify(value, null, 2)}
    </pre>
  );
}

function Time({ at }: { at: string | null }) {
  const intl = useIntl();
  return at === null ? "—" : intl.formatDate(at, { dateStyle: "short", timeStyle: "medium" });
}

/** A state in words, with the code of why, which the runbooks and the logs use. */
function Named({
  prefix,
  name,
  why,
}: {
  prefix: "support.status";
  name: string;
  why: string | null;
}) {
  const intl = useIntl();
  const id = known(prefix, name);
  const words = id === undefined ? name : intl.formatMessage({ id });
  return why === null ? words : `${words} (${why})`;
}
