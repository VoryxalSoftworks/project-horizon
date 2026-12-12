import {
  createContext,
  use,
  useCallback,
  useEffect,
  useMemo,
  useState,
  type ReactNode,
} from "react";
import { IntlProvider } from "react-intl";

import {
  DEFAULT_LOCALE,
  catalogues,
  formattingLocale,
  initialLocale,
  storeLocale,
  type Locale,
} from "./locales";

interface LocaleState {
  locale: Locale;
  setLocale: (locale: Locale) => void;
}

const LocaleContext = createContext<LocaleState | null>(null);

/** Messages and formats for the user's locale; keeps `<html lang>` in step and stores the choice. */
export function I18nProvider({ children }: { children: ReactNode }) {
  const [locale, setLocaleState] = useState<Locale>(initialLocale);

  useEffect(() => {
    document.documentElement.lang = locale;
  }, [locale]);

  const setLocale = useCallback((next: Locale) => {
    setLocaleState(next);
    storeLocale(next);
  }, []);

  const state = useMemo(() => ({ locale, setLocale }), [locale, setLocale]);

  return (
    <LocaleContext value={state}>
      <IntlProvider
        locale={formattingLocale(locale, navigator.languages)}
        defaultLocale={DEFAULT_LOCALE}
        messages={catalogues[locale]}
      >
        {children}
      </IntlProvider>
    </LocaleContext>
  );
}

/** The current locale and a way to change it. */
export function useLocale(): LocaleState {
  const state = use(LocaleContext);
  if (state === null) throw new Error("useLocale needs an I18nProvider above it");
  return state;
}
