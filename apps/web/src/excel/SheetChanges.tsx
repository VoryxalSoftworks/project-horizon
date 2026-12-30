/** The open sheet: what was changed in it, what stands in the way, and sending the rest. */
import {
  useCallback,
  useEffect,
  useId,
  useState,
  useSyncExternalStore,
  type ReactNode,
} from "react";
import { useIntl } from "react-intl";
import { Button, Card, cx, focusRing, TextField } from "@horizon/web-kit/design-system";
import { useFormat } from "@horizon/web-kit/lib";

import type { Me } from "../auth/me";
import { getPlan, type Plan } from "../features/planning/api";
import type { Levels } from "../features/planning/view";
import { meetsLocks, type Edit } from "../features/planning/edits";
import { errorMessage, refusalMessage, statusName } from "../features/planning/messages";
import { PreviewWarning } from "../features/planning/PreviewWarning";
import type { MessageId } from "../i18n/locales";
import type { Problem } from "./changes";
import { describeView } from "./describe";
import { failureOf } from "./failure";
import { planName } from "./ReadPlan";
import { readAll } from "./reading";
import { canSend, isReady, MAX_CHANGES, Review, type Line } from "./review";
import { codesOf } from "./snapshot";
import { readSheet, refreshSheet, type Sheet } from "./workbook";

interface Found {
  sheet: Sheet;
  plan: Plan;
  levels: Levels;
}

/** How often the numbers are read again until they have the edits that were sent. */
const TRIES = 10;
const AGAIN_MS = 1000;

/** Reads the open sheet and how its plan is now. */
async function readOpen(): Promise<Found | null> {
  const sheet = await readSheet();
  if (sheet === undefined) return null;
  return { sheet, ...(await getPlan(sheet.snapshot.planId)) };
}

const NOBODY = () => () => undefined;
const NOT = () => false;

export interface SheetChangesProps {
  me: Me;
  /** Whether cells are on their way, so that nothing else may take the place of this sheet now. */
  onSending: (sending: boolean) => void;
}

export function SheetChanges({ me, onSending }: SheetChangesProps) {
  const intl = useIntl();
  /** undefined: not looked at yet; null: the sheet is of no plan. */
  const [found, setFound] = useState<Found | null>();
  const [review, setReview] = useState<Review>();
  const [busy, setBusy] = useState(true);
  const [said, setSaid] = useState<{ text: string; failed: boolean }>();

  const say = useCallback((text: string, failed = false) => {
    setSaid({ text, failed });
  }, []);

  const look = async (): Promise<Found | null> => {
    const now = await readOpen();
    setFound(now);
    return now;
  };

  const run = useCallback(
    async (work: () => Promise<void>) => {
      setBusy(true);
      setSaid(undefined);
      try {
        await work();
      } catch (error) {
        say(failureOf(intl, error), true);
      } finally {
        setBusy(false);
      }
    },
    [intl, say],
  );

  useEffect(() => {
    readOpen()
      .then(setFound)
      .catch((error: unknown) => {
        say(failureOf(intl, error), true);
      })
      .finally(() => {
        setBusy(false);
      });
  }, [say, intl]);
  useEffect(() => () => review?.close(), [review]);
  // Closing the review now would leave cells unsent, or lose the key that makes sending one again safe.
  const sending = useSyncExternalStore(review?.subscribe ?? NOBODY, review?.isSending ?? NOT);
  useEffect(() => {
    onSending(sending);
    return () => {
      onSending(false);
    };
  }, [sending, onSending]);

  const check = () =>
    run(async () => {
      setReview(undefined);
      const now = await look();
      if (now === null || !mayWrite(me, now.plan)) return;
      const { changes } = now.sheet;
      if (changes.length === 0) say(intl.formatMessage({ id: "excel.sheet.noChanges" }));
      else if (changes.length > MAX_CHANGES)
        say(
          intl.formatMessage(
            { id: "excel.sheet.tooMany" },
            { count: changes.length, most: MAX_CHANGES },
          ),
          true,
        );
      else {
        const next = new Review(now.plan.id, changes);
        setReview(next);
        void next.start();
      }
    });

  /** Puts the plan's numbers of now in the sheet. `applied`: what was sent from it. */
  const refresh = (applied: readonly Line[] = []) =>
    run(async () => {
      if (found === undefined || found === null) return;
      const { sheet } = found;
      say(intl.formatMessage({ id: "excel.sheet.refreshing" }));
      const sent = new Map(
        applied.flatMap(({ change, state }) =>
          state.kind === "applied"
            ? [[change.key, { number: change.value, seq: state.edit.seq }] as const]
            : [],
        ),
      );
      const newest = Math.max(0, ...[...sent.values()].map(({ seq }) => seq));
      let rows = await readAll(sheet.snapshot.planId, sheet.snapshot.view, () => undefined);
      for (let tries = 1; rows.seq < newest && tries < TRIES; tries += 1) {
        await new Promise((resolve) => setTimeout(resolve, AGAIN_MS));
        rows = await readAll(sheet.snapshot.planId, sheet.snapshot.view, () => undefined);
      }
      if (rows.seq < newest) {
        say(intl.formatMessage({ id: "excel.sheet.behind" }), true);
        return;
      }
      const refreshed = await refreshSheet(sheet, rows, sent);
      if (refreshed !== "done") {
        say(intl.formatMessage({ id: `excel.sheet.${refreshed}` }), true);
        return;
      }
      await look();
      say(
        intl.formatMessage({ id: rows.pending ? "excel.sheet.behind" : "excel.sheet.refreshed" }),
      );
    });

  return (
    <Card title={intl.formatMessage({ id: "excel.sheet.title" })}>
      <div className="flex flex-col gap-3">
        {found === null && <p>{intl.formatMessage({ id: "excel.sheet.none" })}</p>}
        {found !== null && found !== undefined && <PlanLine me={me} found={found} />}
        {said !== undefined && <p role={said.failed ? "alert" : "status"}>{said.text}</p>}
        {busy && said === undefined && (
          <p role="status">{intl.formatMessage({ id: "common.loading" })}</p>
        )}
        <div className="flex flex-wrap gap-2">
          {found !== null && found !== undefined && mayWrite(me, found.plan) && (
            <Button size="sm" disabled={busy || sending} onClick={() => void check()}>
              {intl.formatMessage({ id: "excel.sheet.review" })}
            </Button>
          )}
          {found !== null && found !== undefined && (
            <Button
              size="sm"
              variant="secondary"
              disabled={busy || review !== undefined}
              onClick={() => void refresh()}
            >
              {intl.formatMessage({ id: "excel.sheet.refresh" })}
            </Button>
          )}
          <Button
            size="sm"
            variant="ghost"
            disabled={busy || sending}
            onClick={() => {
              setReview(undefined);
              void run(async () => {
                await look();
              });
            }}
          >
            {intl.formatMessage({ id: "excel.sheet.look" })}
          </Button>
        </div>
        {review !== undefined && found !== null && found !== undefined && (
          <Sending
            review={review}
            me={me}
            onEnded={(lines) => {
              setReview(undefined);
              void refresh(lines);
            }}
          />
        )}
        {found !== null && found !== undefined && mayWrite(me, found.plan) && (
          <Problems problems={found.sheet.problems} />
        )}
      </div>
    </Card>
  );
}

const mayWrite = (me: Me, plan: Plan): boolean =>
  me.permissions.includes("consensus.edit") && plan.status === "draft";

function PlanLine({ me, found: { plan, levels, sheet } }: { me: Me; found: Found }) {
  const intl = useIntl();
  return (
    <div>
      <p className="font-medium">{`${planName(intl, plan)} (${statusName(intl, plan.status)})`}</p>
      <p>{describeView(intl, sheet.snapshot.view, levels)}</p>
      {!me.permissions.includes("consensus.edit") ? (
        <p>{intl.formatMessage({ id: "excel.sheet.notAllowed" })}</p>
      ) : (
        plan.status !== "draft" && <p>{intl.formatMessage({ id: "excel.sheet.notDraft" })}</p>
      )}
    </div>
  );
}

function Problems({ problems }: { problems: Problem[] }) {
  const intl = useIntl();
  const { day } = useFormat();
  if (problems.length === 0) return null;
  return (
    <div className="rounded-control border border-warning p-3">
      <p className="font-medium text-warning">
        <span aria-hidden="true">⚠ </span>
        {intl.formatMessage({ id: "excel.problems.title" })}
      </p>
      <ul className="flex flex-col gap-1">
        {problems.slice(0, MAX_CHANGES).map(({ key, why, row = "", period }) => (
          <li key={key}>
            <span className="font-medium">
              {period === undefined
                ? row
                : intl.formatMessage({ id: "excel.problem.where" }, { row, period: day(period) })}
            </span>
            {": "}
            <span>{intl.formatMessage({ id: `excel.problem.${why}` })}</span>
          </li>
        ))}
      </ul>
      {problems.length > MAX_CHANGES && (
        <p>{intl.formatMessage({ id: "common.shown" }, { count: MAX_CHANGES })}</p>
      )}
    </div>
  );
}

function Sending({
  review,
  me,
  onEnded,
}: {
  review: Review;
  me: Me;
  /** Nothing is on its way any more, and something was applied. */
  onEnded: (lines: readonly Line[]) => void;
}) {
  const intl = useIntl();
  const lines = useSyncExternalStore(review.subscribe, review.lines);
  const stopped = useSyncExternalStore(review.subscribe, review.stopped);
  const [reason, setReason] = useState("");
  const [missing, setMissing] = useState(false);
  const ready = lines.filter(canSend).length;
  const left = lines.filter((line) => line.state.kind === "ready" && !canSend(line)).length;
  const over = lines.every(({ state }) => ["applied", "failed", "refused"].includes(state.kind));
  const anyApplied = lines.some(({ state }) => state.kind === "applied");
  const allApplied = lines.every(({ state }) => state.kind === "applied");

  useEffect(() => {
    if (allApplied) onEnded(lines);
    // eslint-disable-next-line react-hooks/exhaustive-deps -- once, when the last one was applied
  }, [allApplied]);

  return (
    <form
      className="flex flex-col gap-3"
      onSubmit={(event) => {
        event.preventDefault();
        setMissing(reason.trim() === "");
        if (reason.trim() !== "" && ready > 0) void review.send(reason.trim());
      }}
    >
      <ul className="flex flex-col gap-3">
        {lines.map((line) => (
          <ChangeLine key={line.change.key} line={line} review={review} me={me} />
        ))}
      </ul>
      {stopped && (
        <div className="flex flex-wrap items-center gap-2">
          <p role="alert">{intl.formatMessage({ id: "excel.send.slow" })}</p>
          <Button size="sm" variant="secondary" onClick={() => void review.look()}>
            {intl.formatMessage({ id: "planning.edits.look" })}
          </Button>
        </div>
      )}
      {!over && (
        <>
          <TextField
            label={intl.formatMessage({ id: "excel.send.reason" })}
            value={reason}
            maxLength={500}
            error={missing ? intl.formatMessage({ id: "planning.edit.reasonMissing" }) : undefined}
            onChange={(event) => {
              setReason(event.target.value);
            }}
          />
          {left > 0 && <p>{intl.formatMessage({ id: "excel.send.left" }, { count: left })}</p>}
          <Button type="submit" disabled={ready === 0}>
            {intl.formatMessage({ id: "excel.send.do" }, { count: ready })}
          </Button>
        </>
      )}
      {anyApplied && !allApplied && !lines.some(({ state }) => isOnItsWay(state.kind)) && (
        <Button
          variant="secondary"
          onClick={() => {
            onEnded(lines);
          }}
        >
          {intl.formatMessage({ id: "excel.sheet.refresh" })}
        </Button>
      )}
    </form>
  );
}

/** Reading the sheet again now would lose it, or what makes its repetition safe. */
const isOnItsWay = (kind: Line["state"]["kind"]): boolean =>
  kind === "sending" || kind === "applying" || kind === "unknown";

function ChangeLine({
  line: { change, seen, state },
  review,
  me,
}: {
  line: Line;
  review: Review;
  me: Me;
}) {
  const intl = useIntl();
  const { day, number } = useFormat();
  const quantity = (value: number) => number(value, { maximumFractionDigits: 2 });
  const { key } = change;
  const now = state.kind === "ready" ? state.preview.before : undefined;
  return (
    <li className="flex flex-col gap-2 rounded-control border border-line p-3">
      <p className="font-medium">
        {intl.formatMessage(
          { id: "excel.problem.where" },
          {
            // The app's word, not the workbook's: a workbook could name a code with it.
            row: codesOf(change.path, intl.formatMessage({ id: "planning.outside" })).join(" · "),
            period: day(change.period),
          },
        )}
      </p>
      <dl className="grid grid-cols-3 gap-2">
        <Fact id="excel.line.read">{quantity(seen.number)}</Fact>
        <Fact id="excel.line.now">{now === undefined ? "…" : quantity(now)}</Fact>
        <Fact id="excel.line.new">{quantity(change.value)}</Fact>
      </dl>
      {state.kind === "ready" && state.conflict && (
        <div className="flex flex-col gap-1 rounded-control border border-warning p-3">
          <p role="alert" className="font-medium text-warning">
            {intl.formatMessage({ id: "excel.conflict" })}
          </p>
          <ul>
            {state.meanwhile.map((edit) => (
              <li key={edit.id}>
                <EditWords edit={edit} me={me} />
              </li>
            ))}
          </ul>
          <Tick
            on={state.agreed}
            onChange={(on) => {
              review.tick(key, "agreed", on);
            }}
          >
            {intl.formatMessage({ id: "excel.conflict.agree" })}
          </Tick>
        </div>
      )}
      {state.kind === "ready" && state.surprises.length > 0 && (
        <PreviewWarning
          ref={null}
          surprises={state.surprises}
          aroundLocks={meetsLocks(state.preview)}
          ticked={state.warned}
          onTick={(on) => {
            review.tick(key, "warned", on);
          }}
          missing={false}
        />
      )}
      <Status state={state} />
      {state.kind === "refused" && (
        <Button size="sm" variant="secondary" onClick={() => void review.again(key)}>
          {intl.formatMessage({ id: "common.retry" })}
        </Button>
      )}
    </li>
  );
}

function Fact({ id, children }: { id: MessageId; children: ReactNode }) {
  const intl = useIntl();
  return (
    <div>
      <dt className="text-fg-muted">{intl.formatMessage({ id })}</dt>
      <dd className="tabular-nums">{children}</dd>
    </div>
  );
}

function Tick({
  on,
  onChange,
  children,
}: {
  on: boolean;
  onChange: (on: boolean) => void;
  children: ReactNode;
}) {
  const id = useId();
  return (
    <div className="flex items-start gap-2">
      <input
        id={id}
        type="checkbox"
        className={cx("mt-0.5 accent-accent", focusRing)}
        checked={on}
        onChange={(event) => {
          onChange(event.target.checked);
        }}
      />
      <label htmlFor={id} className="font-medium">
        {children}
      </label>
    </div>
  );
}

function EditWords({ edit, me }: { edit: Edit; me: Me }) {
  const intl = useIntl();
  const { number } = useFormat();
  return intl.formatMessage(
    { id: "excel.conflict.edit" },
    {
      seq: edit.seq,
      when: intl.formatDate(edit.created_at, { dateStyle: "short", timeStyle: "short" }),
      who: intl.formatMessage({
        id: edit.created_by === me.user_id ? "planning.edits.you" : "planning.edits.other",
      }),
      what: intl.formatMessage(
        { id: `planning.edits.${edit.operation}` },
        { value: number(edit.value, { maximumFractionDigits: 6 }), seq: edit.undoes ?? 0 },
      ),
      reason: edit.reason,
    },
  );
}

/** Where a cell is on its way, in words. */
function Status({ state }: { state: Line["state"] }) {
  const intl = useIntl();
  const { number } = useFormat();
  const text = (id: MessageId) => intl.formatMessage({ id });
  switch (state.kind) {
    case "checking":
      return (
        <p role="status">{text(state.preparing ? "excel.preparing" : "excel.line.checking")}</p>
      );
    case "waiting":
      return <p role="status">{text("planning.edit.waiting")}</p>;
    case "ready":
      return isReady(state) ? <p>{text("excel.line.ready")}</p> : null;
    case "sending":
      return <p role="status">{text("excel.line.sending")}</p>;
    case "unknown":
      return <p role="alert">{text("planning.edit.unknown")}</p>;
    case "applying":
      return <p role="status">{text("planning.edits.pending")}</p>;
    case "applied":
      return <p role="status">{text("excel.line.applied")}</p>;
    case "failed":
      return <p role="alert">{text(refusalMessage(state.edit))}</p>;
    case "refused":
      return (
        <p role="alert">
          {state.lowest !== undefined
            ? intl.formatMessage(
                { id: "planning.lock.lowest" },
                { locked: number(state.lowest, { maximumFractionDigits: 2 }) },
              )
            : text(
                state.code === "plan_version_wrong_state"
                  ? "planning.edit.notDraft"
                  : errorMessage(state.code),
              )}
        </p>
      );
  }
}
