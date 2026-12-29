/** What a flag is for a tenant, and who decided it, in words. */
import { useIntl } from "react-intl";
import { Badge } from "@horizon/web-kit/design-system";

import { known, type MessageId } from "../../i18n/locales";
import type { Flag, PlatformDecision } from "./api";

export type Held = Pick<Flag, "enabled" | "decided_by">;

/** Why a decision was not taken. */
export function flagError(code: string): MessageId {
  return known("flags.error", code) ?? "flags.error.generic";
}

/** What will hold for the tenant once the platform says `decision`. */
export function heldAfter(
  { tenant, environment }: Pick<Flag, "tenant" | "environment">,
  decision: PlatformDecision,
): Held {
  if (decision !== null) return { enabled: decision, decided_by: "platform" };
  if (tenant !== null) return { enabled: tenant, decided_by: "tenant" };
  return { enabled: environment, decided_by: "environment" };
}

export function OnOff({ enabled }: { enabled: boolean }) {
  const intl = useIntl();
  return (
    <Badge tone={enabled ? "success" : "neutral"}>
      {intl.formatMessage({ id: enabled ? "flags.on" : "flags.off" })}
    </Badge>
  );
}
