import { RouterProvider } from "@tanstack/react-router";
import { useState } from "react";

import { I18nProvider } from "../i18n/I18nProvider";
import { FlagsProvider } from "./flags";
import { createAppRouter } from "./router";

/** The app: the router renders the shell (app/AppShell.tsx) around the current screen, in the user's locale,
 * with the tenant's feature flags (app/flags.tsx). */
export function App() {
  const [router] = useState(() => createAppRouter());
  return (
    <I18nProvider>
      <FlagsProvider>
        <RouterProvider router={router} />
      </FlagsProvider>
    </I18nProvider>
  );
}
