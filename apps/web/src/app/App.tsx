import { RouterProvider } from "@tanstack/react-router";
import { useState } from "react";

import { AuthProvider } from "../auth/AuthProvider";
import type { Session } from "../auth/session";
import { I18nProvider } from "../i18n/I18nProvider";
import { FlagsProvider } from "./flags";
import { createAppRouter } from "./router";

/** The app: once the user is signed in (auth/AuthProvider.tsx), the router renders the shell (app/AppShell.tsx)
 * around the current screen, in the user's locale, with the tenant's feature flags (app/flags.tsx). */
export function App({ session }: { session?: Session }) {
  return (
    <I18nProvider>
      <AuthProvider {...(session === undefined ? {} : { session })}>
        <FlagsProvider>
          <Screens />
        </FlagsProvider>
      </AuthProvider>
    </I18nProvider>
  );
}

/** Mounted after the sign-in, so the router starts at the page the user asked for, not at the callback. */
function Screens() {
  const [router] = useState(() => createAppRouter());
  return <RouterProvider router={router} />;
}
