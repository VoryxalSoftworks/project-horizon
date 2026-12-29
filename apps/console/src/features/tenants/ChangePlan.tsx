/**
 * The change of a tenant's plan and limits, in two steps: a form, then a comparison of what is in force with what would
 * be. Only the comparison sends, and it names the version it was made from. When that is no longer the version there, it
 * compares again with what somebody else made of it.
 */
import { useEffect, useRef, useState } from "react";
import { useIntl } from "react-intl";
import { Card, SelectField, TextField } from "@horizon/web-kit/design-system";
import { ActionForm, ApiError, useFormat } from "@horizon/web-kit/lib";

import { useConsole } from "../../auth/SignIn";
import { changePlan, readTenant, type PlanChange, type TenantRead } from "./api";
import { isSame, keepsLess, LIMITED, LIMITS, overLimit, parseLimit, planOf } from "./plan";
import { changeError, LimitText, planName } from "./words";

/** Who made the plan what was asked for: this change, or one before it. */
export type Made = "here" | "before";

export interface ChangePlanProps {
  /** The tenant as it is now, as far as this page knows. */
  read: TenantRead;
  /** The tenant was read again. */
  onRead: (read: TenantRead) => void;
  /** The plan is what was asked for. `latest` is the tenant since; without it, it could not be read again. */
  onMade: (by: Made, latest?: TenantRead) => void;
  onClose: () => void;
}

/** What is typed: the plan, and each limit as text, empty for the plan's own. */
interface Draft {
  plan: string;
  active_series: string;
  planner_seats: string;
}

function draftOf(change: PlanChange | undefined): Draft {
  return {
    plan: change?.plan ?? "",
    active_series: change?.active_series_limit?.toString() ?? "",
    planner_seats: change?.planner_seats_limit?.toString() ?? "",
  };
}

/** The change that was typed, or undefined while something in it is wrong. */
function changeOf(draft: Draft): PlanChange | undefined {
  const active_series_limit = parseLimit(draft.active_series);
  const planner_seats_limit = parseLimit(draft.planner_seats);
  if (draft.plan === "" || active_series_limit === undefined || planner_seats_limit === undefined)
    return undefined;
  return { plan: draft.plan, active_series_limit, planner_seats_limit };
}

export function ChangePlan({ read, onRead, onMade, onClose }: ChangePlanProps) {
  const intl = useIntl();
  const [draft, setDraft] = useState<Draft>(() => draftOf(planOf(read.tenant)));
  const [opened] = useState(() => planOf(read.tenant));
  const [wanted, setWanted] = useState<PlanChange>();
  const { name } = read.tenant;
  return (
    <Card title={intl.formatMessage({ id: "change.title" }, { name })}>
      {wanted === undefined ? (
        <PlanForm
          read={read}
          draft={draft}
          onDraft={setDraft}
          onReview={setWanted}
          onClose={onClose}
        />
      ) : (
        <Review
          read={read}
          opened={opened}
          wanted={wanted}
          onRead={onRead}
          onMade={onMade}
          onBack={() => {
            setWanted(undefined);
          }}
        />
      )}
    </Card>
  );
}

function PlanForm({
  read,
  draft,
  onDraft,
  onReview,
  onClose,
}: {
  read: TenantRead;
  draft: Draft;
  onDraft: (draft: Draft) => void;
  onReview: (change: PlanChange) => void;
  onClose: () => void;
}) {
  const intl = useIntl();
  const { number } = useFormat();
  const { plans } = useConsole();
  const [isChecked, setChecked] = useState(false); // errors show from the first try on
  const change = changeOf(draft);
  const isUnchanged = change !== undefined && isSame(change, planOf(read.tenant));
  const { name } = read.tenant;
  return (
    <ActionForm
      label={intl.formatMessage({ id: "change.title" }, { name })}
      action={intl.formatMessage({ id: "change.review" })}
      message={changeError}
      onSubmit={() => {
        if (change === undefined || isUnchanged) setChecked(true);
        else onReview(change);
        return Promise.resolve();
      }}
      onClose={onClose}
    >
      <SelectField
        label={intl.formatMessage({ id: "change.field.plan" })}
        value={draft.plan}
        error={
          isChecked && draft.plan === "" ? intl.formatMessage({ id: "change.pickPlan" }) : undefined
        }
        onChange={(plan) => {
          onDraft({ ...draft, plan });
        }}
      >
        {draft.plan === "" && (
          <option value="">{intl.formatMessage({ id: "change.pickPlan" })}</option>
        )}
        {plans.map(({ plan }) => (
          <option key={plan} value={plan}>
            {planName(intl, plan)}
          </option>
        ))}
      </SelectField>
      {LIMITED.map((meter) => {
        const planLimit = plans.find(({ plan }) => plan === draft.plan)?.[LIMITS[meter]];
        return (
          <TextField
            key={meter}
            label={intl.formatMessage({ id: `change.field.${meter}` })}
            hint={
              planLimit === undefined
                ? intl.formatMessage({ id: "change.field.hintNoPlan" })
                : intl.formatMessage({ id: "change.field.hint" }, { limit: number(planLimit) })
            }
            error={
              isChecked && parseLimit(draft[meter]) === undefined
                ? intl.formatMessage({ id: "change.field.invalid" })
                : undefined
            }
            inputMode="numeric"
            autoComplete="off"
            value={draft[meter]}
            onChange={(event) => {
              onDraft({ ...draft, [meter]: event.target.value });
            }}
          />
        );
      })}
      {isChecked && isUnchanged && (
        <p role="alert" className="text-sm font-medium">
          {intl.formatMessage({ id: "change.noChange" })}
        </p>
      )}
    </ActionForm>
  );
}

/** What stopped a change that was confirmed: its code, or that somebody else changed the plan first. */
type Stopped = { kind: "error"; code: string } | { kind: "conflict"; isCertain: boolean };

function Review({
  read,
  opened,
  wanted,
  onRead,
  onMade,
  onBack,
}: {
  read: TenantRead;
  /** The plan as it was when the form opened. */
  opened: PlanChange | undefined;
  wanted: PlanChange;
  onRead: (read: TenantRead) => void;
  onMade: (by: Made, latest?: TenantRead) => void;
  onBack: () => void;
}) {
  const intl = useIntl();
  const { api, plans } = useConsole();
  const [stopped, setStopped] = useState<Stopped>();
  const alert = useRef<HTMLParagraphElement>(null);
  const { tenant, version } = read;
  const now = planOf(tenant);
  const conflict = stopped?.kind === "conflict" ? stopped : undefined;
  useEffect(() => {
    if (conflict !== undefined) alert.current?.focus();
  }, [conflict]);

  const send = async () => {
    setStopped(undefined);
    let refused: ApiError | undefined;
    try {
      await changePlan(api, tenant.id, version, wanted);
    } catch (error) {
      refused = error instanceof ApiError ? error : new ApiError("unexpected");
    }
    // Read it again whatever the answer was: for the usage against the new limits, for what somebody else made of the
    // plan, or to learn whether a change whose answer was lost is there.
    let latest: TenantRead;
    try {
      latest = await readTenant(api, tenant.id);
    } catch {
      if (refused === undefined) onMade("here");
      else setStopped({ kind: "error", code: codeOf(refused) });
      return;
    }
    const isThere = isSame(planOf(latest.tenant), wanted);
    if (refused === undefined || isThere) {
      onMade(refused === undefined ? "here" : "before", latest);
    } else if (latest.version !== version) {
      onRead(latest);
      setStopped({ kind: "conflict", isCertain: isCertain(refused) });
    } else {
      setStopped({ kind: "error", code: codeOf(refused) }); // one without an answer can still be under way
    }
  };

  const columns = [
    ...(conflict === undefined ? [] : [{ id: "change.seen", change: opened } as const]),
    { id: "change.before", change: now } as const,
    { id: "change.after", change: wanted } as const,
  ];
  const label = intl.formatMessage({ id: "change.reviewTitle" }, { name: tenant.name });
  return (
    <ActionForm
      label={label}
      action={intl.formatMessage({ id: "change.confirm" })}
      closeLabel={intl.formatMessage({ id: "change.back" })}
      code={stopped?.kind === "error" ? stopped.code : undefined}
      message={changeError}
      onSubmit={send}
      onClose={onBack}
    >
      {conflict !== undefined && (
        <p
          ref={alert}
          role="alert"
          tabIndex={-1}
          className="font-medium text-danger focus:outline-none"
        >
          {intl.formatMessage({
            id: conflict.isCertain ? "change.error.conflict" : "change.error.conflictUnknown",
          })}
        </p>
      )}
      <div className="overflow-x-auto">
        <table className="w-full text-sm">
          <caption className="sr-only">{label}</caption>
          <thead className="text-left text-fg-muted">
            <tr>
              <th scope="col" className="py-2 pr-3">
                {intl.formatMessage({ id: "change.what" })}
              </th>
              {columns.map(({ id }) => (
                <th key={id} scope="col" className="py-2 pr-3">
                  {intl.formatMessage({ id })}
                </th>
              ))}
            </tr>
          </thead>
          <tbody>
            <tr className="border-t border-line-subtle">
              <th scope="row" className="py-2 pr-3 text-left font-medium">
                {intl.formatMessage({ id: "change.field.plan" })}
              </th>
              {columns.map(({ id, change }) => (
                <td key={id} className="py-2 pr-3">
                  {change === undefined
                    ? intl.formatMessage({ id: "plan.none" })
                    : planName(intl, change.plan)}
                </td>
              ))}
            </tr>
            {LIMITED.map((meter) => (
              <tr key={meter} className="border-t border-line-subtle">
                <th scope="row" className="py-2 pr-3 text-left font-medium">
                  {intl.formatMessage({ id: `change.field.${meter}` })}
                </th>
                {columns.map(({ id, change }) => (
                  <td key={id} className="py-2 pr-3">
                    {change === undefined ? (
                      intl.formatMessage({ id: "usage.noLimit" })
                    ) : (
                      <LimitText change={change} meter={meter} />
                    )}
                  </td>
                ))}
              </tr>
            ))}
          </tbody>
        </table>
      </div>
      {overLimit(wanted, tenant, plans).map((meter) => (
        <p key={meter} className="font-medium text-warning">
          {intl.formatMessage({ id: `change.over.${meter}` })}
        </p>
      ))}
      {keepsLess(wanted, tenant, plans) && (
        <p className="font-medium text-warning">{intl.formatMessage({ id: "change.keepsLess" })}</p>
      )}
      <p className="text-fg-muted">{intl.formatMessage({ id: "change.audited" })}</p>
    </ActionForm>
  );
}

/** Whether the service itself refused, so that nothing was changed. Anything else can have come after the change. */
function isCertain({ problem }: ApiError): boolean {
  const { status } = (problem ?? {}) as { status?: unknown };
  return typeof status === "number" && status >= 400 && status < 500;
}

/** What to say of a change that did not come back as made. */
function codeOf(refused: ApiError): string {
  return isCertain(refused) ? refused.code : "unknown";
}
