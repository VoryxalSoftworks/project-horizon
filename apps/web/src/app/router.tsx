import {
  Outlet,
  createRootRoute,
  createRoute,
  createRouter,
  type RouterHistory,
} from "@tanstack/react-router";
import { useIntl } from "react-intl";

import { useLocale } from "../i18n/I18nProvider";
import type { MessageId } from "../i18n/locales";
import { AppShell, type NavItem } from "./AppShell";
import { HomePage } from "./HomePage";
import { useTheme } from "./theme";

/** The side navigation. A feature adds its route below and its entry here. */
export const navigation: readonly { to: string; labelId: MessageId }[] = [
  { to: "/", labelId: "home.navLabel" },
];

function Root() {
  const { choice, setChoice } = useTheme();
  const { locale, setLocale } = useLocale();
  const intl = useIntl();
  const items: NavItem[] = navigation.map(({ to, labelId }) => ({
    to,
    label: intl.formatMessage({ id: labelId }),
  }));
  return (
    <AppShell
      navigation={items}
      themeChoice={choice}
      onThemeChange={setChoice}
      locale={locale}
      onLocaleChange={setLocale}
    >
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
