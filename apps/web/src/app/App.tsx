import { RouterProvider } from "@tanstack/react-router";
import { useState } from "react";

import { createAppRouter } from "./router";

/** The app: the router renders the shell (app/AppShell.tsx) around the current screen. */
export function App() {
  const [router] = useState(() => createAppRouter());
  return <RouterProvider router={router} />;
}
