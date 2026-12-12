import { RouterProvider } from "@tanstack/react-router";
import { useState } from "react";

import { I18nProvider } from "../i18n/I18nProvider";
import { createAppRouter } from "./router";

/** The app: the router renders the shell (app/AppShell.tsx) around the current screen, in the user's locale. */
export function App() {
  const [router] = useState(() => createAppRouter());
  return (
    <I18nProvider>
      <RouterProvider router={router} />
    </I18nProvider>
  );
}
