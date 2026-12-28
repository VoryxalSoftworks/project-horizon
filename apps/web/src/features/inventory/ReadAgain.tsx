import { useIntl } from "react-intl";
import { Button } from "@horizon/web-kit/design-system";

/** Newer balances replaced the ones of a list, and they were deleted: it has to start again. */
export function ReadAgain({ onClick }: { onClick: () => void }) {
  const intl = useIntl();
  return (
    <Button size="sm" variant="secondary" className="mt-3" onClick={onClick}>
      {intl.formatMessage({ id: "inventory.readAgain" })}
    </Button>
  );
}
