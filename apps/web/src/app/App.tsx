import { RouterProvider } from "@tanstack/react-router";
import { Suspense, lazy, useState } from "react";
import type { Session } from "@horizon/web-kit/session";

import { AuthProvider, useAccount } from "../auth/AuthProvider";
import { I18nProvider } from "../i18n/I18nProvider";
import { FlagsProvider } from "./flags";
import { PublicPage, isDevelopersPage } from "./PublicPage";
import { createAppRouter } from "./router";

// Loaded only by who opens it, like the contract it shows.
const DevelopersPage = lazy(() => import("../features/developers/DevelopersPage"));

/** The app: once the user is signed in (auth/AuthProvider.tsx), the router renders the shell (app/AppShell.tsx)
 * around the current screen, in the user's locale, with the tenant's feature flags (app/flags.tsx). The developer
 * portal is the one page open to anyone: it renders without a sign-in and asks the API nothing. */
export function App({ session }: { session?: Session }) {
  if (isDevelopersPage(window.location.pathname))
    return (
      <I18nProvider>
        <PublicPage>
          <Suspense>
            <DevelopersPage />
          </Suspense>
        </PublicPage>
      </I18nProvider>
    );
  return (
    <I18nProvider>
      <AuthProvider {...(session === undefined ? {} : { session })}>
        <SignedIn />
      </AuthProvider>
    </I18nProvider>
  );
}

function SignedIn() {
  const { me } = useAccount();
  return (
    <FlagsProvider readAs={me.permissions.join()}>
      <Screens />
    </FlagsProvider>
  );
}

/** Mounted after the sign-in, so the router starts at the page the user asked for, not at the callback. */
function Screens() {
  const [router] = useState(() => createAppRouter());
  return <RouterProvider router={router} />;
}
