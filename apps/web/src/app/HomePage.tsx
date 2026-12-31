import { useLayoutEffect, useRef, useState } from "react";
import { FormattedMessage } from "react-intl";

import { useAccount } from "../auth/AuthProvider";
import { Invitation } from "../features/admin/Invitation";

/** The landing page after sign-in, also from an invitation's mail. Feature screens link from the navigation as they
 * arrive. */
export function HomePage() {
  const { me } = useAccount();
  const noRole = me.permissions.length === 0;
  const [cameWithout] = useState(noRole);
  return (
    <div className="flex max-w-3xl flex-col gap-3">
      <h1 className="text-2xl font-semibold">
        <FormattedMessage id="home.title" />
      </h1>
      <p className="text-fg-muted">
        <FormattedMessage id="home.intro" />
      </p>
      {noRole && (
        <>
          <Invitation />
          <p>
            <FormattedMessage id="home.noRole" />
          </p>
        </>
      )}
      {cameWithout && !noRole && <Joined />}
    </div>
  );
}

/** Takes the focus: the button that accepted, which had it, is gone. */
function Joined() {
  const said = useRef<HTMLParagraphElement>(null);
  useLayoutEffect(() => {
    said.current?.focus();
  }, []);
  return (
    <p ref={said} tabIndex={-1} className="focus:outline-none">
      <FormattedMessage id="admin.invitation.joined" />
    </p>
  );
}
