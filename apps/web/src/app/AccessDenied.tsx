import { FormattedMessage } from "react-intl";

/** What a screen's place shows to a user who may not open it. The address stays, so they can ask for access to it. */
export function AccessDenied() {
  return (
    <div className="flex max-w-3xl flex-col gap-3">
      <h1 className="text-2xl font-semibold">
        <FormattedMessage id="access.denied.title" />
      </h1>
      <p className="text-fg-muted">
        <FormattedMessage id="access.denied.body" />
      </p>
    </div>
  );
}
