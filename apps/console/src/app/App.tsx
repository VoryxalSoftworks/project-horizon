import { RouterProvider } from "@tanstack/react-router";
import { useState } from "react";
import { LocaleProvider } from "@horizon/web-kit/i18n";
import type { Session } from "@horizon/web-kit/session";

import { SignIn } from "../auth/SignIn";
import { session as appSession } from "../auth/session";
import { catalogues, LOCALES } from "../i18n/locales";
import { createConsoleRouter } from "./router";

/** The console: its screens show once a platform admin is signed in. */
export function App({ session = appSession }: { session?: Session }) {
  return (
    <LocaleProvider locales={LOCALES} catalogues={catalogues}>
      <SignIn session={session}>
        <Screens />
      </SignIn>
    </LocaleProvider>
  );
}

/** Mounted after the sign-in, so the router starts at the page asked for, not at the callback. */
function Screens() {
  const [router] = useState(() => createConsoleRouter());
  return <RouterProvider router={router} />;
}
