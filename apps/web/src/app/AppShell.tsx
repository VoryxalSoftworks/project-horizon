import { Link } from "@tanstack/react-router";
import { useId, type ChangeEvent, type MouseEvent, type ReactNode } from "react";
import { useIntl } from "react-intl";

import { Button, ThemeToggle, cx, focusRing, type ThemeChoice } from "../design-system";
import { LOCALES, isLocale, type Locale } from "../i18n/locales";
import { ApiVersion } from "./ApiVersion";

export interface NavItem {
  to: string;
  label: string;
}

export interface AppShellProps {
  /** The side navigation; each feature adds its entry in app/router.tsx. */
  navigation: readonly NavItem[];
  themeChoice: ThemeChoice;
  onThemeChange: (choice: ThemeChoice) => void;
  locale: Locale;
  onLocaleChange: (locale: Locale) => void;
  /** The signed-in user's name, when the identity provider gave one. */
  userName: string | null;
  /** The organization the user works in. */
  organization: string;
  /** Undefined when there is no session to end (the development identity). */
  onSignOut: (() => void) | undefined;
  /** Undefined for a user of one organization. */
  onSwitchOrganization: (() => void) | undefined;
  children: ReactNode;
}

const MAIN_ID = "main";

/** Each language in its own name ("Português (Brasil)", "English"), so anyone can find theirs. */
function nameOf(locale: Locale): string {
  const name = new Intl.DisplayNames([locale], { type: "language" }).of(locale) ?? locale;
  return name.charAt(0).toLocaleUpperCase(locale) + name.slice(1);
}

/** Computed once: the names don't change with the UI language. */
const languageNames = Object.fromEntries(
  LOCALES.map((locale) => [locale, nameOf(locale)]),
) as Record<Locale, string>;

function skipToMain(event: MouseEvent<HTMLAnchorElement>) {
  // Move focus ourselves: following "#main" would also change the router's location.
  event.preventDefault();
  document.getElementById(MAIN_ID)?.focus();
}

/** The frame around every screen: skip link, header, side navigation and the main landmark. */
export function AppShell({
  navigation,
  themeChoice,
  onThemeChange,
  locale,
  onLocaleChange,
  userName,
  organization,
  onSignOut,
  onSwitchOrganization,
  children,
}: AppShellProps) {
  const intl = useIntl();
  const languageId = useId();

  function changeLocale(event: ChangeEvent<HTMLSelectElement>) {
    if (isLocale(event.target.value)) onLocaleChange(event.target.value);
  }

  return (
    <div className="flex min-h-screen flex-col bg-surface text-fg">
      <a
        href={`#${MAIN_ID}`}
        onClick={skipToMain}
        className={cx(
          "sr-only rounded-control bg-surface px-3 py-2 text-sm font-medium text-fg",
          "focus:not-sr-only focus:fixed focus:top-2 focus:left-2 focus:z-50",
          focusRing,
        )}
      >
        {intl.formatMessage({ id: "shell.skipToContent" })}
      </a>
      <header className="flex items-center justify-between gap-4 border-b border-line-subtle px-4 py-3">
        <Link to="/" className={cx("rounded-control text-base font-semibold", focusRing)}>
          {intl.formatMessage({ id: "app.productName" })}
        </Link>
        <div className="flex items-center gap-3">
          <p className="text-right text-xs">
            <span className="block font-medium">{organization}</span>
            {userName !== null && (
              <span className="block text-fg-muted">
                <span className="sr-only">{intl.formatMessage({ id: "shell.signedInAs" })} </span>
                {userName}
              </span>
            )}
          </p>
          {onSwitchOrganization !== undefined && (
            <Button size="sm" variant="secondary" onClick={onSwitchOrganization}>
              {intl.formatMessage({ id: "shell.switchOrganization" })}
            </Button>
          )}
          <label htmlFor={languageId} className="sr-only">
            {intl.formatMessage({ id: "shell.language" })}
          </label>
          <select
            id={languageId}
            value={locale}
            onChange={changeLocale}
            className={cx(
              "rounded-control border border-line bg-surface px-2 py-1 text-xs font-medium text-fg",
              focusRing,
            )}
          >
            {LOCALES.map((option) => (
              <option key={option} value={option} lang={option}>
                {languageNames[option]}
              </option>
            ))}
          </select>
          <ThemeToggle
            value={themeChoice}
            onValueChange={onThemeChange}
            labels={{
              label: intl.formatMessage({ id: "theme.label" }),
              light: intl.formatMessage({ id: "theme.light" }),
              dark: intl.formatMessage({ id: "theme.dark" }),
              system: intl.formatMessage({ id: "theme.system" }),
            }}
          />
          {onSignOut !== undefined && (
            <Button size="sm" variant="secondary" onClick={onSignOut}>
              {intl.formatMessage({ id: "auth.signOut" })}
            </Button>
          )}
        </div>
      </header>
      <div className="flex flex-1">
        <nav
          aria-label={intl.formatMessage({ id: "shell.mainNavigation" })}
          className="w-56 shrink-0 border-r border-line-subtle p-3"
        >
          <ul className="flex flex-col gap-1">
            {navigation.map((item) => (
              <li key={item.to}>
                <Link
                  to={item.to}
                  activeOptions={{ exact: item.to === "/" }}
                  className={cx(
                    "block rounded-control px-3 py-2 text-sm text-fg-muted hover:bg-surface-raised hover:text-fg",
                    "aria-[current=page]:bg-surface-raised aria-[current=page]:font-medium aria-[current=page]:text-fg",
                    focusRing,
                  )}
                >
                  {item.label}
                </Link>
              </li>
            ))}
          </ul>
          <ApiVersion />
        </nav>
        <main id={MAIN_ID} tabIndex={-1} className="min-w-0 flex-1 p-6 focus:outline-none">
          {children}
        </main>
      </div>
    </div>
  );
}
