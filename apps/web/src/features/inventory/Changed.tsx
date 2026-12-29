import { useIntl, type IntlShape } from "react-intl";

import { useAccount } from "../../auth/AuthProvider";
import { Card, cx, focusRing } from "../../design-system";
import { useFormat, type Formatters } from "../../lib/format";
import { reasonName, unitsOf } from "./messages";
import type { Change } from "./usePurchases";

/** What somebody else did to the suggestions of a decision, which wrote nothing. */
export function Changed({ changes }: { changes: Change[] }) {
  const intl = useIntl();
  const format = useFormat();
  const { me } = useAccount();
  const title = intl.formatMessage({ id: "purchases.changed.title" });
  return (
    <Card title={title}>
      <div
        role="group"
        aria-label={title}
        // eslint-disable-next-line jsx-a11y/no-noninteractive-tabindex -- a long list scrolls by keyboard
        tabIndex={0}
        className={cx("max-h-96 overflow-y-auto", focusRing)}
      >
        <ul className="flex flex-col gap-1">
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
      </div>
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
