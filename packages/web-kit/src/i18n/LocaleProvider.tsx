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

import { formattingLocale, initialLocale, storeLocale, type Locales } from "./locales";

export interface LocaleState<L extends string> {
  locale: L;
  setLocale: (locale: L) => void;
}

const LocaleContext = createContext<LocaleState<string> | null>(null);

export interface LocaleProviderProps<L extends string> {
  /** The app's languages, its default first. */
  locales: Locales<L>;
  catalogues: Record<L, Record<string, string>>;
  children: ReactNode;
}

/** Messages and formats for the user's locale; keeps `<html lang>` in step and stores the choice. */
export function LocaleProvider<L extends string>({
  locales,
  catalogues,
  children,
}: LocaleProviderProps<L>) {
  const [locale, setLocaleState] = useState<L>(() => initialLocale(locales));

  useEffect(() => {
    document.documentElement.lang = locale;
  }, [locale]);

  const setLocale = useCallback((next: string) => {
    setLocaleState(next as L); // `useLocaleState<L>` takes nothing else
    storeLocale(next);
  }, []);

  const state = useMemo(() => ({ locale, setLocale }), [locale, setLocale]);

  return (
    <LocaleContext value={state}>
      <IntlProvider
        locale={formattingLocale(locale, navigator.languages)}
        defaultLocale={locales[0]}
        messages={catalogues[locale]}
      >
        {children}
      </IntlProvider>
    </LocaleContext>
  );
}

/** The current locale and a way to change it. Each app names its own locales in `L`, once. */
export function useLocaleState<L extends string>(): LocaleState<L> {
  const state = use(LocaleContext);
  if (state === null) throw new Error("useLocaleState needs a LocaleProvider above it");
  return state as unknown as LocaleState<L>; // a context has no type parameter of its own
}
