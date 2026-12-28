import { useEffect, useRef, useState } from "react";
import { useIntl } from "react-intl";

import { useAccount, useCan } from "../../auth/AuthProvider";
import { Badge, Button, Card } from "../../design-system";
import { ActionForm } from "../../lib/ActionForm";
import { ApiError } from "../../lib/apiError";
import { useFormat } from "../../lib/format";
import type { Plan } from "./api";
import {
  movePlan,
  movesFor,
  publishedPlan,
  readPlan,
  STEPS,
  wasMoved,
  type Move,
  type Seen,
} from "./lifecycle";
import { errorMessage, statusName } from "./messages";
import { NewVersion } from "./NewVersion";

/** Refusals that say the step was not taken. After any other failure, only the plan itself can tell. */
const NOT_TAKEN = new Set(["plan_version_not_found", "unauthenticated", "rate_limited"]);

const codeOf = (error: unknown) => (error instanceof ApiError ? error.code : "unexpected");

type Notice =
  | { kind: "done"; move: Move }
  /** Someone else moved the plan first. */
  | { kind: "changed" }
  | { kind: "failed"; code: string };

export interface PlanHeaderProps {
  plan: Plan;
  /** Whether it is known to have no demand review: with one, nobody submits it directly. */
  isDirect: boolean;
  /** The API says that it has one: somebody else gave it. */
  onReview: () => void;
  /** The plan as it is now: a step was taken, here or by someone else. */
  onPlan: (plan: Plan) => void;
  /** A new version was made from this one. */
  onCopied: (plan: Plan) => void;
}

/** What a plan is, where its life is, and the steps that the person may take from there. */
export function PlanHeader({
  plan,
  isDirect,
  onReview,
  onPlan: setPlan,
  onCopied,
}: PlanHeaderProps) {
  const intl = useIntl();
  const can = useCan();
  const { me } = useAccount();
  const [reading, setReading] = useState(false);
  const [asked, setAsked] = useState<{ move: Move; seen: Seen; code?: string }>();
  const [notice, setNotice] = useState<Notice>();
  /** The API refused the person: their access changed since the app read it. */
  const [refused, setRefused] = useState(false);
  /** The form of a new version is open, or being sent. */
  const [copying, setCopying] = useState<"open" | "sending">();
  const copyOpener = useRef<HTMLButtonElement>(null);
  const opener = useRef<HTMLElement>(null);
  const said = useRef<HTMLDivElement>(null);
  useEffect(() => {
    if (notice !== undefined) said.current?.focus(); // what had the focus is gone
  }, [notice]);

  const end = (ended: Notice) => {
    setAsked(undefined);
    setNotice(ended);
  };

  /** Opens the confirmation on the plan as it is now. */
  const ask = async (move: Move) => {
    setReading(true);
    setNotice(undefined);
    try {
      const seen = await readPlan(plan.id);
      setPlan(seen.plan);
      if (seen.plan.status !== STEPS[move].from) {
        end({ kind: "changed" });
        return;
      }
      if (move === "publish") {
        seen.replaces = await publishedPlan(plan.scope);
        if (seen.replaces?.id === plan.id) {
          // Published between the two reads.
          setPlan(seen.replaces);
          end({ kind: "changed" });
          return;
        }
      }
      setAsked({ move, seen });
    } catch (error) {
      end({ kind: "failed", code: codeOf(error) });
    } finally {
      setReading(false);
    }
  };

  /** After a failure: the step was taken, or someone else took one, or it can be tried again. */
  const settle = async (move: Move, seen: Seen, code: string) => {
    if (code === "forbidden") {
      setRefused(true);
      end({ kind: "failed", code });
      return;
    }
    if (code === "demand_review_open") {
      onReview();
      end({ kind: "failed", code });
      return;
    }
    if (NOT_TAKEN.has(code)) {
      setAsked({ move, seen, code });
      return;
    }
    let now: Seen;
    try {
      now = await readPlan(plan.id);
    } catch {
      setAsked({ move, seen, code: "outcome_unknown" });
      return;
    }
    setPlan(now.plan);
    if (now.version === seen.version) setAsked({ move, seen, code });
    else
      end(
        wasMoved(now.plan, move, me.user_id, code) ? { kind: "done", move } : { kind: "changed" },
      );
  };

  const confirm = async (move: Move, seen: Seen) => {
    setAsked({ move, seen });
    try {
      if (move === "publish") {
        // The plan's revision does not cover the version that it replaces.
        const replaces = await publishedPlan(plan.scope);
        if (replaces?.id === plan.id) {
          await settle(move, seen, "plan_version_wrong_state");
          return;
        }
        if (replaces?.id !== seen.replaces?.id) {
          // Closed, not redrawn: a second press of the same button must not confirm what nobody read.
          end({ kind: "failed", code: "replaced_plan_changed" });
          return;
        }
      }
      setPlan(await movePlan(seen, move));
      end({ kind: "done", move });
    } catch (error) {
      await settle(move, seen, codeOf(error));
    }
  };

  const moves = refused ? [] : movesFor(plan, can).filter((move) => move !== "submit" || isDirect);
  const canCopy = can("consensus.edit");
  return (
    <>
      <div className="flex flex-wrap items-center gap-3">
        <h1 className="text-2xl font-semibold">{plan.name}</h1>
        <Badge tone={plan.status === "published" ? "success" : "neutral"}>
          {statusName(intl, plan.status)}
        </Badge>
        <p className="text-fg-muted">
          {intl.formatMessage(
            { id: "planning.version" },
            { scope: plan.scope, version: plan.version },
          )}
        </p>
        {(moves.length > 0 || canCopy) && (
          <div className="ml-auto flex flex-wrap gap-2">
            {moves.map((move) => (
              <Button
                key={move}
                size="sm"
                variant="secondary"
                disabled={asked !== undefined || copying !== undefined}
                aria-disabled={reading}
                aria-expanded={asked?.move === move}
                onClick={(event) => {
                  if (reading) return;
                  opener.current = event.currentTarget;
                  void ask(move);
                }}
              >
                {intl.formatMessage({ id: `planning.move.${move}` })}
              </Button>
            ))}
            {canCopy && (
              <Button
                ref={copyOpener}
                size="sm"
                variant="secondary"
                disabled={asked !== undefined || copying === "sending"}
                aria-disabled={reading}
                aria-expanded={copying !== undefined}
                onClick={() => {
                  if (reading) return;
                  setNotice(undefined);
                  setCopying((before) => (before === undefined ? "open" : undefined));
                }}
              >
                {intl.formatMessage({ id: "planning.copy.title" })}
              </Button>
            )}
          </div>
        )}
      </div>
      <History plan={plan} />
      <div ref={said} tabIndex={-1} className="focus:outline-none">
        {notice !== undefined && <Said notice={notice} plan={plan} />}
      </div>
      {copying !== undefined && (
        <Card title={intl.formatMessage({ id: "planning.copy.title" })}>
          <NewVersion
            plan={plan}
            onMade={onCopied}
            onSending={(sending) => {
              setCopying(sending ? "sending" : "open");
            }}
            onClose={() => {
              setCopying(undefined);
              copyOpener.current?.focus();
            }}
          />
        </Card>
      )}
      {asked !== undefined && (
        <Card title={intl.formatMessage({ id: `planning.move.${asked.move}` })}>
          <ActionForm
            label={intl.formatMessage({ id: `planning.move.${asked.move}` })}
            action={intl.formatMessage({ id: `planning.confirm.${asked.move}` })}
            danger={asked.move === "publish" || asked.move === "freeze"}
            code={asked.code}
            message={errorMessage}
            onSubmit={() => confirm(asked.move, asked.seen)}
            onClose={() => {
              setAsked(undefined);
              // Not disabled any more only once this is drawn.
              setTimeout(() => opener.current?.focus());
            }}
          >
            <Consequences move={asked.move} seen={asked.seen} />
          </ActionForm>
        </Card>
      )}
    </>
  );
}

/** How the last step ended. */
function Said({ notice, plan }: { notice: Notice; plan: Plan }) {
  const intl = useIntl();
  switch (notice.kind) {
    case "done":
      return (
        <p role="status" className="font-medium">
          {intl.formatMessage({ id: `planning.moved.${notice.move}` })}
        </p>
      );
    case "changed":
      return (
        <p role="alert" className="font-medium">
          {intl.formatMessage(
            { id: "planning.moved.changed" },
            { status: statusName(intl, plan.status) },
          )}
        </p>
      );
    case "failed":
      return (
        <p role="alert" className="font-medium text-danger">
          {intl.formatMessage({ id: errorMessage(notice.code) })}
        </p>
      );
  }
}

/** What the step does, and what cannot be undone. */
function Consequences({ move, seen: { plan, replaces } }: { move: Move; seen: Seen }) {
  const intl = useIntl();
  const { me } = useAccount();
  if (move !== "publish") return <p>{intl.formatMessage({ id: `planning.about.${move}` })}</p>;
  return (
    <div className="flex flex-col gap-2">
      <p>{intl.formatMessage({ id: "planning.about.publish" })}</p>
      <p>
        {replaces === undefined
          ? intl.formatMessage({ id: "planning.about.replacesNone" })
          : intl.formatMessage(
              { id: "planning.about.replaces" },
              { name: replaces.name, version: replaces.version },
            )}
      </p>
      {replaces !== undefined && replaces.version > plan.version && (
        <p className="font-medium text-warning">
          {intl.formatMessage({ id: "planning.about.replacesNewer" })}
        </p>
      )}
      {plan.submitted_by === me.user_id && (
        <p className="font-medium text-warning">
          {intl.formatMessage({ id: "planning.about.own" })}
        </p>
      )}
    </div>
  );
}

/** When each step was taken, and whether it was by the person who reads it: the API has no names for the others. */
function History({ plan }: { plan: Plan }) {
  const intl = useIntl();
  const { date } = useFormat();
  const { me } = useAccount();
  const steps = [
    { id: "created", at: plan.created_at, by: plan.created_by },
    { id: "submitted", at: plan.submitted_at, by: plan.submitted_by },
    { id: "published", at: plan.published_at, by: plan.published_by },
    { id: "superseded", at: plan.superseded_at, by: null },
    { id: "frozen", at: plan.frozen_at, by: plan.frozen_by },
  ] as const;
  return (
    <ul className="flex flex-wrap gap-x-4 gap-y-1 text-sm text-fg-muted">
      {steps.map(
        ({ id, at, by }) =>
          at !== null && (
            <li key={id}>
              {intl.formatMessage(
                { id: `planning.history.${id}` },
                { day: date(new Date(at)), you: by === me.user_id ? "yes" : "no" },
              )}
            </li>
          ),
      )}
    </ul>
  );
}
