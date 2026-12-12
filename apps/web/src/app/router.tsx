import {
  Outlet,
  createRootRoute,
  createRoute,
  createRouter,
  type RouterHistory,
} from "@tanstack/react-router";

import { AppShell, type NavItem } from "./AppShell";
import { HomePage } from "./HomePage";
import { messages } from "./messages";
import { useTheme } from "./theme";

/** The side navigation. A feature adds its route below and its entry here. */
export const navigation: readonly NavItem[] = [{ to: "/", label: messages.home.navLabel }];

function Root() {
  const { choice, setChoice } = useTheme();
  return (
    <AppShell navigation={navigation} themeChoice={choice} onThemeChange={setChoice}>
      <Outlet />
    </AppShell>
  );
}

const rootRoute = createRootRoute({ component: Root });

const homeRoute = createRoute({ getParentRoute: () => rootRoute, path: "/", component: HomePage });

const routeTree = rootRoute.addChildren([homeRoute]);

/** The app's router; tests pass a memory history. */
export function createAppRouter(history?: RouterHistory) {
  return createRouter({ routeTree, ...(history === undefined ? {} : { history }) });
}
