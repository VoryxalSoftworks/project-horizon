import { RouterProvider, createMemoryHistory } from "@tanstack/react-router";
import { render } from "@testing-library/react";
import type { Session } from "@horizon/web-kit/session";

import { createAppRouter } from "../app/router";
import { AuthProvider } from "../auth/AuthProvider";
import { I18nProvider } from "../i18n/I18nProvider";

/** Renders the whole app at `path`, signed in as the API's `/v1/me` says. */
export function openApp(path: string, session: Session) {
  const router = createAppRouter(createMemoryHistory({ initialEntries: [path] }));
  render(
    <I18nProvider>
      <AuthProvider session={session} devServer>
        <RouterProvider router={router} />
      </AuthProvider>
    </I18nProvider>,
  );
  return router;
}
