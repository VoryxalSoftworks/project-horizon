/** The words for what the console's service names, and a limit as the screens show it. */
import { useIntl, type IntlShape } from "react-intl";
import { Badge, type BadgeTone } from "@horizon/web-kit/design-system";
import { useFormat } from "@horizon/web-kit/lib";

import { useConsole } from "../../auth/SignIn";
import { known, type MessageId } from "../../i18n/locales";
import type { Meter, PlanChange, Tenant } from "./api";
import { limitIn, type LimitedMeter } from "./plan";

/** Why something could not be read. */
export function readError(code: string): MessageId {
  return known("error", code) ?? "error.generic";
}

/** Why a change was not made. */
export function changeError(code: string): MessageId {
  return known("change.error", code) ?? "change.error.generic";
}

/** A plan in words; one that this version does not know keeps its name. */
export function planName(intl: IntlShape, plan: string): string {
  const id = known("plan", plan);
  return id === undefined ? plan : intl.formatMessage({ id });
}

const statusTones: Record<Tenant["status"], BadgeTone> = {
  active: "success",
  suspended: "warning",
  closing: "warning",
  erasing: "danger",
  erased: "neutral",
};

export function TenantStatus({ status }: { status: Tenant["status"] }) {
  const intl = useIntl();
  return <Badge tone={statusTones[status]}>{intl.formatMessage({ id: `status.${status}` })}</Badge>;
}

const stateTones: Record<Meter["state"], BadgeTone> = {
  ok: "success",
  warning: "warning",
  limit_reached: "danger",
  blocked: "danger",
};

export function LimitState({ state }: { state: Meter["state"] }) {
  const intl = useIntl();
  return (
    <Badge tone={stateTones[state]}>{intl.formatMessage({ id: `usage.state.${state}` })}</Badge>
  );
}

/** The limit that a plan and its limits give, and whose it is: the plan's or the tenant's own. */
export function LimitText({ change, meter }: { change: PlanChange; meter: LimitedMeter }) {
  const intl = useIntl();
  const { number } = useFormat();
  const { plans } = useConsole();
  const { limit, isPlans } = limitIn(change, meter, plans);
  return intl.formatMessage(
    { id: isPlans ? "plan.fromPlan" : "plan.own" },
    { limit: limit === undefined ? "?" : number(limit) },
  );
}
