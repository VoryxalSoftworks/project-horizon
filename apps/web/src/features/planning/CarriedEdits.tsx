import { Link } from "@tanstack/react-router";
import { useEffect, useRef, type ReactNode, type Ref } from "react";
import { useIntl } from "react-intl";

import { Badge, Button, Card, focusRing } from "../../design-system";
import { Failure } from "../../lib/Failure";
import { MoreButton } from "../../lib/MoreButton";
import { useLoad } from "../../lib/useLoad";
import type { Plan } from "./api";
import { undone, type CarriedEdit, type Edit } from "./edits";
import { useEditWords } from "./EditLines";
import { readPlan } from "./lifecycle";
import { errorMessage, refusalMessage } from "./messages";
import type { Carried } from "./useCarried";
import type { Levels } from "./view";

export interface MadeFromProps {
  plan: Plan;
  /** The id of the version that it was made from. */
  basedOn: string;
  /** The person has just made the plan: the form that had the focus is gone. */
  takesFocus: boolean;
}

/** Which version a plan was made from. */
export function MadeFrom({ plan, basedOn, takesFocus }: MadeFromProps) {
  const intl = useIntl();
  const earlier = useLoad(() => readPlan(basedOn), basedOn);
  const line = useRef<HTMLParagraphElement>(null);
  const isRead = earlier.kind !== "loading";
  useEffect(() => {
    // Once it says all it has to, and not from where the person went meanwhile.
    if (takesFocus && isRead && document.activeElement === document.body) line.current?.focus();
  }, [takesFocus, isRead]);
  const link = (words: ReactNode[]) => (
    <Link
      key="link"
      to="/plans/$planId"
      params={{ planId: basedOn }}
      className="text-accent underline"
    >
      {words}
    </Link>
  );
  return (
    <p ref={line} tabIndex={-1} className="text-sm focus:outline-none">
      {earlier.kind === "loading" && intl.formatMessage({ id: "planning.madeFrom.loading" })}
      {earlier.kind === "failed" &&
        intl.formatMessage({ id: "planning.madeFrom.unknown" }, { link })}
      {earlier.kind === "ready" &&
        intl.formatMessage(
          { id: "planning.madeFrom" },
          {
            link,
            name: earlier.value.plan.name,
            version: earlier.value.plan.version,
            same: earlier.value.plan.run_id === plan.run_id ? "yes" : "no",
          },
        )}
    </p>
  );
}

export interface CarriedStatusProps {
  /** Takes the focus when the report is asked for again: the button that had it goes. */
  ref: Ref<HTMLParagraphElement>;
  carried: Carried;
  onLook: () => void;
  /** Goes to the edits to look at. */
  onShow: () => void;
}

/** Where the edits of the earlier version are. In the page from the start, so that a screen reader says each change. */
export function CarriedStatus({ ref, carried, onLook, onShow }: CarriedStatusProps) {
  const intl = useIntl();
  const status = statusOf(carried);
  return (
    <div className="flex flex-wrap items-center gap-3 text-sm">
      <p
        ref={ref}
        role="status"
        tabIndex={-1}
        className="font-medium empty:sr-only focus:outline-none"
      >
        {status !== undefined && intl.formatMessage({ id: status })}
      </p>
      {carried.stopped && (
        <Button size="sm" variant="secondary" onClick={onLook}>
          {intl.formatMessage({ id: "planning.edits.look" })}
        </Button>
      )}
      {status === "planning.carried.some" && (
        <Button size="sm" variant="secondary" onClick={onShow}>
          {intl.formatMessage({ id: "planning.carried.show" })}
        </Button>
      )}
    </div>
  );
}

function statusOf({ pages, carrying, waited, stopped }: Carried) {
  if (stopped) return "planning.carried.slow";
  if (carrying) return "planning.carried.waiting";
  if (pages.state === "loading") return waited ? "common.loading" : undefined;
  if (pages.state === "failed") return undefined; // the card says why
  if (pages.items.length > 0) return "planning.carried.some";
  return waited ? "planning.carried.done" : undefined;
}

export interface CarriedCardProps {
  ref: Ref<HTMLElement>;
  carried: Carried;
  onLook: () => void;
  /** The plan's edits that are here: one of them can have taken back an edit of the report. */
  edits: readonly Edit[];
  levels: Levels;
}

/** The edits of the earlier version to look at again: not applied, or with another effect than there. */
export function CarriedCard({ ref, carried, onLook, edits, levels }: CarriedCardProps) {
  const intl = useIntl();
  const words = useEditWords(levels);
  const { pages, stopped } = carried;
  if (stopped || pages.state === "loading") return null;
  const gone = undone(edits);
  return (
    <Card
      ref={ref}
      tabIndex={-1}
      className={focusRing}
      title={intl.formatMessage({ id: "planning.carried.title" })}
    >
      {pages.state === "failed" && (
        <Failure message={errorMessage} code={pages.code ?? "unexpected"} onRetry={onLook} />
      )}
      {pages.state === "ready" && (
        <p className="text-fg-muted">
          {intl.formatMessage({
            id: pages.items.length === 0 ? "planning.carried.none" : "planning.carried.about",
          })}
        </p>
      )}
      {pages.items.length > 0 && (
        <div className="overflow-x-auto">
          <table className="w-full text-sm">
            <thead className="text-left text-fg-muted">
              <tr>
                {(
                  [
                    "planning.edits.column.seq",
                    "planning.edits.column.what",
                    "planning.carried.column.before",
                    "planning.carried.column.now",
                    "planning.carried.column.why",
                  ] as const
                ).map((id) => (
                  <th key={id} scope="col" className="py-2 pr-4 font-medium">
                    {intl.formatMessage({ id })}
                  </th>
                ))}
              </tr>
            </thead>
            <tbody>
              {pages.items.map((edit) => (
                <tr key={edit.id} className="border-t border-line-subtle align-top">
                  <th scope="row" className="py-2 pr-4 text-left font-normal">
                    {edit.seq}
                  </th>
                  <td className="min-w-52 py-2 pr-4">
                    <span className="font-medium">{words.what(edit)}</span>
                    <br />
                    {words.numbers(edit)}
                    <p className="text-fg-muted">{words.how(edit)}</p>
                  </td>
                  <td className="py-2 pr-4">{words.added(edit.delta_before)}</td>
                  <td className="py-2 pr-4">
                    {edit.delta === null
                      ? intl.formatMessage({ id: "planning.carried.nothing" })
                      : words.added(edit.delta)}
                  </td>
                  <td className="py-2">
                    <Why edit={edit} isUndone={gone.has(edit.seq)} />
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}
      <MoreButton message={errorMessage} pages={pages} />
    </Card>
  );
}

/** Why an edit is to be looked at, in words. */
function Why({ edit, isUndone }: { edit: CarriedEdit; isUndone: boolean }) {
  const intl = useIntl();
  if (isUndone) return <Badge>{intl.formatMessage({ id: "planning.edits.undone" })}</Badge>;
  if (edit.status !== "failed")
    return <Badge tone="warning">{intl.formatMessage({ id: "planning.carried.changed" })}</Badge>;
  return (
    <>
      <Badge tone="danger">{intl.formatMessage({ id: "planning.carried.failed" })}</Badge>
      <p>{intl.formatMessage({ id: refusalMessage(edit) })}</p>
    </>
  );
}
