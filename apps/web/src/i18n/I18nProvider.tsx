import type { ReactNode } from "react";
import { LocaleProvider, useLocaleState, type LocaleState } from "@horizon/web-kit/i18n";

import { catalogues, LOCALES, type Locale } from "./locales";

/** Messages and formats for the user's locale. */
export function I18nProvider({ children }: { children: ReactNode }) {
  return (
    <LocaleProvider locales={LOCALES} catalogues={catalogues}>
      {children}
    </LocaleProvider>
  );
}

/** The current locale and a way to change it. */
export function useLocale(): LocaleState<Locale> {
  return useLocaleState<Locale>();
}
