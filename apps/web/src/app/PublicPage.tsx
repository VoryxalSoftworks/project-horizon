import type { ReactNode } from "react";
import { useIntl } from "react-intl";
import { cx, focusRing, ThemeToggle } from "@horizon/web-kit/design-system";
import { LanguageSelect } from "@horizon/web-kit/i18n";
import { useTheme } from "@horizon/web-kit/lib";

import { useLocale } from "../i18n/I18nProvider";
import { LOCALES } from "../i18n/locales";

/** The developer portal's address: the one page of the app that needs no sign-in. */
export const DEVELOPERS_PATH = "/developers";

export function isDevelopersPage(pathname: string): boolean {
  return pathname.replace(/\/+$/, "") === DEVELOPERS_PATH;
}

/** The frame around a page anyone may read: no user, no organization, and no call to the API. */
export function PublicPage({ children }: { children: ReactNode }) {
  const intl = useIntl();
  const { choice, setChoice } = useTheme();
  const { locale, setLocale } = useLocale();
  return (
    <div className="flex min-h-screen flex-col bg-surface text-fg">
      <header className="flex flex-wrap items-center justify-between gap-4 border-b border-line-subtle px-4 py-3">
        <a href="/" className={cx("rounded-control text-base font-semibold", focusRing)}>
          {intl.formatMessage({ id: "developers.openApp" })}
        </a>
        <div className="flex items-center gap-3">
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
        </div>
      </header>
      <main className="mx-auto w-full max-w-4xl p-6">{children}</main>
    </div>
  );
}
