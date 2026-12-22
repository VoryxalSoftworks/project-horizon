import { FormattedMessage } from "react-intl";

import { useAccount } from "../auth/AuthProvider";

/** The landing page after sign-in. Feature screens link from the navigation as they arrive. */
export function HomePage() {
  const { me } = useAccount();
  return (
    <div className="flex max-w-3xl flex-col gap-3">
      <h1 className="text-2xl font-semibold">
        <FormattedMessage id="home.title" />
      </h1>
      <p className="text-fg-muted">
        <FormattedMessage id="home.intro" />
      </p>
      {me.permissions.length === 0 && (
        <p>
          <FormattedMessage id="home.noRole" />
        </p>
      )}
    </div>
  );
}
