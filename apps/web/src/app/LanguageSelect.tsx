import { useId, type ChangeEvent } from "react";
import { useIntl } from "react-intl";
import { cx, focusRing } from "@horizon/web-kit/design-system";

import { LOCALES, isLocale, type Locale } from "../i18n/locales";

/** Each language in its own name ("Português (Brasil)", "English"), so anyone can find theirs. */
function nameOf(locale: Locale): string {
  const name = new Intl.DisplayNames([locale], { type: "language" }).of(locale) ?? locale;
  return name.charAt(0).toLocaleUpperCase(locale) + name.slice(1);
}

/** Computed once: the names don't change with the UI language. */
const languageNames = Object.fromEntries(
  LOCALES.map((locale) => [locale, nameOf(locale)]),
) as Record<Locale, string>;

/** The choice of the UI's language. */
export function LanguageSelect({
  locale,
  onLocaleChange,
}: {
  locale: Locale;
  onLocaleChange: (locale: Locale) => void;
}) {
  const intl = useIntl();
  const id = useId();

  function change(event: ChangeEvent<HTMLSelectElement>) {
    if (isLocale(event.target.value)) onLocaleChange(event.target.value);
  }

  return (
    <>
      <label htmlFor={id} className="sr-only">
        {intl.formatMessage({ id: "shell.language" })}
      </label>
      <select
        id={id}
        value={locale}
        onChange={change}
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
    </>
  );
}
