import { useId, type ChangeEvent } from "react";

import { cx, focusRing } from "../design-system";
import { isOneOf, type Locales } from "./locales";

/** Each language in its own name ("Português (Brasil)", "English"), so anyone can find theirs. */
function nameOf(locale: string): string {
  const name = new Intl.DisplayNames([locale], { type: "language" }).of(locale) ?? locale;
  return name.charAt(0).toLocaleUpperCase(locale) + name.slice(1);
}

export interface LanguageSelectProps<L extends string> {
  /** Its accessible name. */
  label: string;
  locales: Locales<L>;
  locale: L;
  onLocaleChange: (locale: L) => void;
}

/** The choice of the UI's language. */
export function LanguageSelect<L extends string>({
  label,
  locales,
  locale,
  onLocaleChange,
}: LanguageSelectProps<L>) {
  const id = useId();

  function change(event: ChangeEvent<HTMLSelectElement>) {
    if (isOneOf(locales, event.target.value)) onLocaleChange(event.target.value);
  }

  return (
    <>
      <label htmlFor={id} className="sr-only">
        {label}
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
        {locales.map((option) => (
          <option key={option} value={option} lang={option}>
            {nameOf(option)}
          </option>
        ))}
      </select>
    </>
  );
}
