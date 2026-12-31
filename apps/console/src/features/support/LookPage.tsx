import { Link } from "@tanstack/react-router";
import { useCallback, useEffect, useRef, useState, type ReactElement } from "react";
import { useIntl } from "react-intl";
import { Button } from "@horizon/web-kit/design-system";
import { ApiError, Failure, useFormat, usePages } from "@horizon/web-kit/lib";

import { useConsole } from "../../auth/SignIn";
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
import {
  Agents,
  Deliveries,
  Mappings,
  Plans,
  Schedules,
  TenantSettings,
  Webhooks,
} from "./LaterSections";
import {
  Detail,
  Fact,
  Json,
  Listed,
  Named,
  NUMBERS_SINCE,
  Row,
  Time,
  useRefusal,
  type SectionProps,
} from "./parts";
import { RunNumbers } from "./Numbers";
import { AccessState } from "./SupportCard";

/** How often the page asks whether the access is still open. That reads nothing of the tenant's. */
export const ASK_MS = 15_000;
/** How long it waits for the answer. After that it cannot tell, and shows nothing. */
export const ANSWER_MS = 10_000;

type State = { access?: SupportAccess; code?: string };

/** The sections, and since which version of the approved list support may open each. The service, and the database behind
 * it, decide: this only offers no button that they would refuse. */
const SECTIONS = {
  runs: { since: 1, Shown: Runs },
  loads: { since: 1, Shown: Loads },
  plans: { since: 2, Shown: Plans },
  schedules: { since: 2, Shown: Schedules },
  tenantSettings: { since: 2, Shown: TenantSettings },
  agents: { since: 2, Shown: Agents },
  mappings: { since: 2, Shown: Mappings },
  webhooks: { since: 2, Shown: Webhooks },
  deliveries: { since: 2, Shown: Deliveries },
} as const satisfies Record<
  string,
  { since: number; Shown: (props: SectionProps) => ReactElement }
>;
type Section = keyof typeof SECTIONS;
const NAMES = Object.keys(SECTIONS) as Section[];

const canLook = (access?: SupportAccess) => access?.state === "open" && access.mine;

/** What a tenant's admin let support see, while the access is open. It shows nothing that nobody opened, and clears what
 * it shows once the access is not open, or when it cannot tell. */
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
  const covers = access.list_version ?? 0;
  const covered = NAMES.filter((name) => SECTIONS[name].since <= covers);
  const Shown = section === undefined ? undefined : SECTIONS[section].Shown;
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
          {covers < NUMBERS_SINCE && <p>{intl.formatMessage({ id: "support.earlierList" })}</p>}
          <div className="flex flex-wrap gap-3">
            {covered.map((one) => (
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
          {Shown !== undefined && (
            <Shown
              key={section}
              access={{ tenantId, accessId }}
              covers={covers}
              onRefused={refused}
            />
          )}
        </>
      )}
    </div>
  );
}

function Runs(props: SectionProps) {
  const { access, covers, onRefused } = props;
  const intl = useIntl();
  const { api } = useConsole();
  const { day } = useFormat();
  const [round, setRound] = useState(0);
  const [opened, setOpened] = useState<{ id: string; part: "settings" | "numbers" }>();
  const toggle = (id: string, part: "settings" | "numbers") => {
    setOpened((before) => (before?.id === id && before.part === part ? undefined : { id, part }));
  };
  const isOpen = (id: string, part: "settings" | "numbers") =>
    opened?.id === id && opened.part === part;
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
          isOpen={isOpen(run.id, "settings")}
          onToggle={() => {
            toggle(run.id, "settings");
          }}
          second={
            covers < NUMBERS_SINCE
              ? undefined
              : {
                  more: "support.numbers",
                  isOpen: isOpen(run.id, "numbers"),
                  onToggle: () => {
                    toggle(run.id, "numbers");
                  },
                }
          }
        >
          {isOpen(run.id, "numbers") ? (
            <RunNumbers {...props} runId={run.id} />
          ) : (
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
          )}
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
