import { useIntl, type IntlShape } from "react-intl";

import { useAccount } from "../../auth/AuthProvider";
import { Card } from "../../design-system";
import { useFormat, type Formatters } from "../../lib/format";
import { reasonName, unitsOf } from "./messages";
import type { Change } from "./usePurchases";

/** What somebody else did to the suggestions of a decision, which wrote nothing. */
export function Changed({ changes }: { changes: Change[] }) {
  const intl = useIntl();
  const format = useFormat();
  const { me } = useAccount();
  return (
    <Card title={intl.formatMessage({ id: "purchases.changed.title" })}>
      <ul className="flex max-h-96 flex-col gap-1 overflow-y-auto">
        {changes.map((change) => (
          <li key={change.now.id} className="wrap-anywhere">
            <strong className="font-medium">
              {intl.formatMessage(
                { id: "purchases.of" },
                { item: change.now.item_code, location: change.now.location_code },
              )}
            </strong>{" "}
            {wordsOf(intl, format, change, me.user_id)}
          </li>
        ))}
      </ul>
    </Card>
  );
}

function wordsOf(
  intl: IntlShape,
  format: Formatters,
  { before, now }: Change,
  userId: string,
): string {
  if (now.state !== before.state)
    return intl.formatMessage(
      { id: `purchases.changed.${now.state}` },
      {
        by: intl.formatMessage({
          id: now.decided_by === userId ? "planning.edits.you" : "planning.edits.other",
        }),
        reason: now.reason === null ? "" : reasonName(intl, now.reason),
      },
    );
  if (now.quantity !== before.quantity)
    return intl.formatMessage(
      { id: "purchases.changed.quantity" },
      { now: unitsOf(format, now.quantity), before: unitsOf(format, before.quantity) },
    );
  return intl.formatMessage({ id: "purchases.changed.same" });
}
