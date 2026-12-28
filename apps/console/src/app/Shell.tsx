import { Link } from "@tanstack/react-router";
import type { ReactNode } from "react";
import { useIntl } from "react-intl";
import { Button, cx, focusRing, ThemeToggle } from "@horizon/web-kit/design-system";
import { LanguageSelect, useLocaleState } from "@horizon/web-kit/i18n";
import { useTheme } from "@horizon/web-kit/lib";

import { useConsole } from "../auth/SignIn";
import { LOCALES, type Locale } from "../i18n/locales";

const MAIN_ID = "main";

/** The frame around every screen: skip link, header and the main landmark. */
export function Shell({ children }: { children: ReactNode }) {
  const intl = useIntl();
  const { signOut } = useConsole();
  const { locale, setLocale } = useLocaleState<Locale>();
  const { choice, setChoice } = useTheme();
  return (
    <div className="flex min-h-screen flex-col bg-surface text-fg">
      <a
        href={`#${MAIN_ID}`}
        onClick={(event) => {
          // Move focus ourselves: following "#main" would also change the router's location.
          event.preventDefault();
          document.getElementById(MAIN_ID)?.focus();
        }}
        className={cx(
          "sr-only rounded-control bg-surface px-3 py-2 text-sm font-medium text-fg",
          "focus:not-sr-only focus:fixed focus:top-2 focus:left-2 focus:z-50",
          focusRing,
        )}
      >
        {intl.formatMessage({ id: "shell.skipToContent" })}
      </a>
      <header className="flex flex-wrap items-center justify-between gap-4 border-b border-line-subtle px-4 py-3">
        <Link to="/tenants" className={cx("rounded-control text-base font-semibold", focusRing)}>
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
      </header>
      <main id={MAIN_ID} tabIndex={-1} className="min-w-0 flex-1 p-6 focus:outline-none">
        {children}
      </main>
    </div>
  );
}
