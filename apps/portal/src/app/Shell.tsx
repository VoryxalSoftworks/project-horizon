import { Link, useRouterState } from "@tanstack/react-router";
import { useLayoutEffect, useRef, type ReactNode } from "react";
import { useIntl } from "react-intl";
import { Button, cx, focusRing, ThemeToggle } from "@horizon/web-kit/design-system";
import { LanguageSelect, useLocaleState } from "@horizon/web-kit/i18n";
import { useTheme } from "@horizon/web-kit/lib";

import { usePortal } from "../auth/SignIn";
import { LOCALES, type Locale } from "../i18n/locales";
import { NotAnOrder } from "./NotAnOrder";

/** The frame around every page: skip link, header, what the numbers are, and the main landmark. */
export function Shell({ children }: { children: ReactNode }) {
  const intl = useIntl();
  const { signOut } = usePortal();
  const { locale, setLocale } = useLocaleState<Locale>();
  const { choice, setChoice } = useTheme();
  const main = useRef<HTMLElement>(null);
  const page = useRouterState({ select: (state) => state.location.pathname });
  const shown = useRef(page);
  useLayoutEffect(() => {
    // The link that led here is gone, and the focus with it: the keyboard goes on from the new page.
    if (shown.current !== page) main.current?.focus();
    shown.current = page;
  }, [page]);
  return (
    <div className="flex min-h-screen flex-col bg-surface text-fg">
      <a
        href="#main"
        onClick={(event) => {
          // Move focus ourselves: following "#main" would also change the router's location.
          event.preventDefault();
          main.current?.focus();
        }}
        className={cx(
          "sr-only rounded-control bg-surface px-3 py-2 text-sm font-medium text-fg",
          "focus:not-sr-only focus:fixed focus:top-2 focus:left-2 focus:z-50",
          focusRing,
        )}
      >
        {intl.formatMessage({ id: "shell.skipToContent" })}
      </a>
      <header className="border-b border-line-subtle">
        <div className="flex flex-wrap items-center justify-between gap-4 px-4 py-3">
          <Link
            to="/"
            activeOptions={{ exact: true }}
            className={cx("rounded-control text-base font-semibold", focusRing)}
          >
            {intl.formatMessage({ id: "app.productName" })}
          </Link>
          <div className="flex flex-wrap items-center gap-3">
            <LanguageSelect
              label={intl.formatMessage({ id: "shell.language" })}
              locales={LOCALES}
              locale={locale}
              onLocaleChange={setLocale}
            />
            <ThemeToggle
              value={choice}
              onValueChange={setChoice}
              labels={{
                label: intl.formatMessage({ id: "theme.label" }),
                light: intl.formatMessage({ id: "theme.light" }),
                dark: intl.formatMessage({ id: "theme.dark" }),
                system: intl.formatMessage({ id: "theme.system" }),
              }}
            />
            <Button size="sm" variant="secondary" onClick={signOut}>
              {intl.formatMessage({ id: "auth.signOut" })}
            </Button>
          </div>
        </div>
        <NotAnOrder className="border-t border-line-subtle bg-surface-raised px-4 py-2" />
      </header>
      <main ref={main} id="main" tabIndex={-1} className="min-w-0 flex-1 p-6 focus:outline-none">
        {children}
      </main>
    </div>
  );
}
