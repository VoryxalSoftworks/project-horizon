import type { IntlShape } from "react-intl";
import { useIntl } from "react-intl";
import { Badge, type BadgeTone } from "@horizon/web-kit/design-system";

import type { SimulationScope, SimulationSummary } from "./simulations";

const TONES: Record<SimulationSummary["status"], BadgeTone> = {
  running: "accent",
  completed: "success",
  failed: "danger",
};

export function StatusBadge({ status }: Pick<SimulationSummary, "status">) {
  const intl = useIntl();
  return (
    <Badge tone={TONES[status]}>{intl.formatMessage({ id: `simulations.status.${status}` })}</Badge>
  );
}

/** What a simulation was narrowed to, in words. */
export function scopeWords(intl: IntlShape, scope: SimulationScope): string {
  const { segments = [], location_code: location, item_code: item } = scope;
  const parts = [
    ...(segments.length > 0
      ? [
          intl.formatMessage(
            { id: "simulations.scope.segments" },
            { count: segments.length, codes: intl.formatList(segments) },
          ),
        ]
      : []),
    ...(location == null
      ? []
      : [intl.formatMessage({ id: "simulations.scope.location" }, { code: location })]),
    ...(item == null ? [] : [intl.formatMessage({ id: "simulations.scope.item" }, { code: item })]),
  ];
  return parts.length === 0
    ? intl.formatMessage({ id: "simulations.scope.all" })
    : parts.join(" · ");
}
