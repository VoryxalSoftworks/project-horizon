import { useEffect, useRef, useState } from "react";
import { useIntl } from "react-intl";

import { useAccount, useCan } from "../../auth/AuthProvider";
import { Badge, Button, Card } from "../../design-system";
import { ActionForm } from "../../lib/ActionForm";
import { Failure } from "../../lib/Failure";
import type { Plan } from "./api";
import { ownerOf, signOff, type DemandReview, type Reviewed, type ReviewOwner } from "./reviews";
import { errorMessage, reviewError, statusName } from "./messages";
import { codeOf } from "./patience";
import { ReviewForm } from "./ReviewForm";
import type { DemandReviewRead } from "./useDemandReview";

type Notice =
  | { kind: "read" | "set" | "signed" | "sent" | "stale" | "gone" }
  /** The plan is no draft any more. */
  | { kind: "changed"; status: string }
  | { kind: "failed"; code: string };

/** Refusals that say that the plan has newer numbers than those that were to be signed. */
const STALE = new Set(["demand_review_stale", "adjustments_pending"]);

export interface DemandReviewCardProps {
  plan: Plan;
  read: DemandReviewRead;
  /** The newest edit that the numbers on screen include; undefined while they are not the plan's newest. */
  seq: number | undefined;
  /** The grid shows less than the whole plan. */
  narrowed: boolean;
  /** The plan has an edit that the page may not know: its numbers are looked at again. */
  onStale: () => void;
  /** The plan is in another state. */
  onMoved: () => void;
}

/** Who has to sign a plan off, until when, and who did. A planner sets it on a draft, and its owners sign it. */
export function DemandReviewCard({
  plan,
  read: { found, code, read, keep },
  seq,
  narrowed,
  onStale,
  onMoved,
}: DemandReviewCardProps) {
  const intl = useIntl();
  const can = useCan();
  const { me } = useAccount();
  const [reading, setReading] = useState(false);
  const [asked, setAsked] = useState<
    | { kind: "set"; from: DemandReview | null }
    | { kind: "sign"; seq: number; version: string; code?: string }
  >();
  const [notice, setNotice] = useState<Notice>();
  const opener = useRef<HTMLElement>(null);
  const said = useRef<HTMLDivElement>(null);
  useEffect(() => {
    if (notice !== undefined) said.current?.focus(); // what had the focus is gone
  }, [notice]);

  const isDraft = plan.status === "draft";
  const canSet = isDraft && can("consensus.edit");
  const review = found?.review;
  const mine = review === undefined ? undefined : ownerOf(review, me.user_id);
  const canSign = isDraft && can("stages.approve") && mine?.signed_at === null;

  if (review === undefined && code === undefined && !canSet && notice === undefined) return null;

  const end = (ended: Notice) => {
    setAsked(undefined);
    setNotice(ended);
  };
  const close = () => {
    setAsked(undefined);
    // Not disabled any more only once this is drawn.
    setTimeout(() => opener.current?.focus());
  };
  const stale = () => {
    onStale();
    end({ kind: "stale" });
  };

  /** Opens a form on the review as it is now. */
  const ask = async (kind: "set" | "sign") => {
    if (reading) return;
    setReading(true);
    setNotice(undefined);
    try {
      const now = await read();
      if (now !== null && now.review.plan_status !== "draft")
        end({ kind: "changed", status: now.review.plan_status });
      else if (kind === "set") setAsked({ kind, from: now?.review ?? null });
      else if (now === null || ownerOf(now.review, me.user_id)?.signed_at !== null)
        end({ kind: "gone" });
      else if (seq === undefined || now.review.seq !== seq) stale();
      else setAsked({ kind, seq, version: now.version });
    } catch (error) {
      end({ kind: "failed", code: codeOf(error) });
    } finally {
      setReading(false);
    }
  };

  const signed = ({ review: now }: Reviewed) => {
    end({ kind: now.plan_status === "draft" ? "signed" : "sent" });
  };
  const sign = async (of: { seq: number; version: string }) => {
    setAsked({ kind: "sign", ...of });
    try {
      const answer = await signOff(plan.id, of.seq, of.version);
      keep(answer);
      signed(answer);
    } catch (error) {
      const refused = codeOf(error);
      if (STALE.has(refused)) {
        read().catch(() => {}); // the card says why
        stale();
        return;
      }
      // An answer can be lost after the sign-off was made: only the review can tell.
      let now: Reviewed | null;
      try {
        now = await read();
      } catch {
        setAsked({ kind: "sign", ...of, code: "unexpected" });
        return;
      }
      const own = now === null ? undefined : ownerOf(now.review, me.user_id);
      if (now === null || own === undefined) end({ kind: "gone" });
      else if (own.signed_at !== null) signed(now);
      else if (now.review.plan_status !== "draft" || refused === "precondition_failed")
        end({ kind: "changed", status: now.review.plan_status }); // also one that was sent back since
      else if (now.review.seq !== of.seq) stale();
      else if (refused === "forbidden") end({ kind: "failed", code: refused });
      else setAsked({ kind: "sign", seq: of.seq, version: now.version, code: refused });
    }
  };

  const isBusy = asked !== undefined;
  const setWords = intl.formatMessage({
    id: review === undefined ? "planning.review.set" : "planning.review.change",
  });
  return (
    <Card
      title={intl.formatMessage({ id: "planning.review.title" })}
      actions={
        canSet &&
        found !== undefined && (
          <Button
            size="sm"
            variant="secondary"
            disabled={isBusy}
            aria-disabled={reading}
            aria-expanded={asked?.kind === "set"}
            onClick={(event) => {
              opener.current = event.currentTarget;
              void ask("set");
            }}
          >
            {setWords}
          </Button>
        )
      }
    >
      <div className="flex flex-col gap-3">
        <div ref={said} tabIndex={-1} className="focus:outline-none">
          {notice !== undefined && <Said notice={notice} />}
        </div>
        {code !== undefined && (
          <Failure
            code={code}
            message={(one) =>
              one === "unauthenticated" ? errorMessage(one) : "planning.review.unread"
            }
            onRetry={() => {
              read().then(
                () => {
                  setNotice({ kind: "read" }); // the button that had the focus is gone
                },
                () => {}, // `code` says why
              );
            }}
          />
        )}
        {found === undefined && code === undefined && (
          <p role="status">{intl.formatMessage({ id: "common.loading" })}</p>
        )}
        {found === null && <p>{intl.formatMessage({ id: "planning.review.none" })}</p>}
        {review !== undefined && <Signatures review={review} />}
        {canSign && (
          <div className="flex flex-wrap items-center gap-3">
            <Button
              size="sm"
              disabled={isBusy}
              aria-disabled={reading || seq === undefined}
              aria-expanded={asked?.kind === "sign"}
              aria-describedby={seq === undefined ? "review-not-yet" : undefined}
              onClick={(event) => {
                if (seq === undefined) return;
                opener.current = event.currentTarget;
                void ask("sign");
              }}
            >
              {intl.formatMessage({ id: "planning.review.sign" })}
            </Button>
            {seq === undefined && (
              <p id="review-not-yet" className="text-fg-muted">
                {intl.formatMessage({ id: "planning.review.notYet" })}
              </p>
            )}
          </div>
        )}
        {asked?.kind === "sign" && (
          <ActionForm
            label={intl.formatMessage({ id: "planning.review.sign" })}
            action={intl.formatMessage({ id: "planning.review.confirm" })}
            code={asked.code}
            message={reviewError}
            onSubmit={() => sign({ seq: asked.seq, version: asked.version })}
            onClose={close}
          >
            <p>{intl.formatMessage({ id: "planning.review.about" })}</p>
            {narrowed && (
              <p className="font-medium text-warning">
                {intl.formatMessage({ id: "planning.review.narrowed" })}
              </p>
            )}
          </ActionForm>
        )}
        {asked?.kind === "set" && (
          <ReviewForm
            planId={plan.id}
            label={setWords}
            from={asked.from}
            onSet={(answer) => {
              keep(answer);
              end({ kind: "set" });
            }}
            onMoved={() => {
              onMoved();
              end({ kind: "failed", code: "plan_version_wrong_state" });
            }}
            onClose={() => {
              read().catch(() => {}); // a change whose answer was lost is there
              close();
            }}
          />
        )}
      </div>
    </Card>
  );
}

function Said({ notice }: { notice: Notice }) {
  const intl = useIntl();
  switch (notice.kind) {
    case "read":
    case "set":
    case "signed":
    case "sent":
      return (
        <p role="status" className="font-medium">
          {intl.formatMessage({ id: `planning.review.said.${notice.kind}` })}
        </p>
      );
    case "stale":
    case "gone":
      return (
        <p role="alert" className="font-medium">
          {intl.formatMessage({ id: `planning.review.said.${notice.kind}` })}
        </p>
      );
    case "changed":
      return (
        <p role="alert" className="font-medium">
          {intl.formatMessage(
            { id: "planning.moved.changed" },
            { status: statusName(intl, notice.status) },
          )}
        </p>
      );
    case "failed":
      return (
        <p role="alert" className="font-medium text-danger">
          {intl.formatMessage({
            id:
              notice.code === "plan_version_wrong_state"
                ? "planning.review.said.noDraft"
                : reviewError(notice.code),
          })}
        </p>
      );
  }
}

/** The deadline, and each owner with when they signed. */
function Signatures({ review }: { review: DemandReview }) {
  const intl = useIntl();
  const { me } = useAccount();
  const when = (time: string) =>
    intl.formatDate(time, {
      day: "2-digit",
      month: "2-digit",
      year: "numeric",
      hour: "2-digit",
      minute: "2-digit",
      timeZoneName: "short",
    });
  const name = ({ user_id, email }: ReviewOwner) => {
    const words = email ?? intl.formatMessage({ id: "planning.review.noAddress" });
    return user_id === me.user_id
      ? intl.formatMessage({ id: "planning.review.you" }, { name: words })
      : words;
  };
  const signed = review.owners.filter((one) => one.signed_at !== null).length;
  return (
    <>
      <p className="flex flex-wrap items-center gap-2">
        {intl.formatMessage({ id: "planning.review.due" }, { when: when(review.due_at) })}
        {review.overdue && (
          <Badge tone="danger">{intl.formatMessage({ id: "planning.review.overdue" })}</Badge>
        )}
      </p>
      <p>
        {intl.formatMessage(
          { id: "planning.review.progress" },
          { signed, all: review.owners.length },
        )}
      </p>
      <ul className="flex flex-col">
        {review.owners.map((owner) => (
          <li
            key={owner.user_id}
            className="flex flex-wrap items-center justify-between gap-3 border-t border-line-subtle py-2"
          >
            <span className="min-w-0 break-words">{name(owner)}</span>
            {owner.signed_at === null ? (
              <Badge>{intl.formatMessage({ id: "planning.review.unsigned" })}</Badge>
            ) : (
              <Badge tone="success">
                {intl.formatMessage(
                  { id: "planning.review.signedAt" },
                  { when: when(owner.signed_at) },
                )}
              </Badge>
            )}
          </li>
        ))}
      </ul>
    </>
  );
}
