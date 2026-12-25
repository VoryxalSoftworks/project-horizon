/**
 * The UI's languages and their message catalogues (10-frontend §5). pt-BR is the default and the
 * reference: every other catalogue has exactly its keys (catalogues.test.ts), and a message id that
 * is not in pt-BR does not type-check.
 */
import en from "./en.json";
import es419 from "./es-419.json";
import ptBR from "./pt-BR.json";

export const LOCALES = ["pt-BR", "en", "es-419"] as const;
export type Locale = (typeof LOCALES)[number];
export const DEFAULT_LOCALE: Locale = "pt-BR";

/** Where the browser keeps a copy of the user's choice, for before the sign-in. The profile has the choice itself. */
export const LOCALE_STORAGE_KEY = "horizon.locale";

export type MessageId = keyof typeof ptBR;
export const catalogues: Record<Locale, Record<MessageId, string>> = {
  "pt-BR": ptBR,
  en,
  "es-419": es419,
};

declare global {
  // react-intl reads the allowed message ids from here, so `formatMessage({ id })` is checked.
  // eslint-disable-next-line @typescript-eslint/no-namespace
  namespace FormatjsIntl {
    interface Message {
      ids: MessageId;
    }
  }
}

export function isLocale(value: string): value is Locale {
  return (LOCALES as readonly string[]).includes(value);
}

/** The supported locale for a BCP 47 tag: the same tag, else the same language ("pt-PT" → pt-BR). */
function supported(tag: string): Locale | undefined {
  const exact = LOCALES.find((locale) => locale.toLowerCase() === tag.toLowerCase());
  if (exact !== undefined) return exact;
  const language = tag.split("-")[0]?.toLowerCase();
  return LOCALES.find((locale) => locale.split("-")[0]?.toLowerCase() === language);
}

/** The stored choice if it is supported, else the first supported browser language, else pt-BR. */
export function negotiateLocale(stored: string | null, browser: readonly string[]): Locale {
  if (stored !== null && isLocale(stored)) return stored;
  for (const tag of browser) {
    const locale = supported(tag);
    if (locale !== undefined) return locale;
  }
  return DEFAULT_LOCALE;
}

/** A browser tag for Spanish in one country ("es-AR"), whose numbers and dates es-419 should use. */
function isSpanishCountry(tag: string): boolean {
  try {
    const { language, region } = new Intl.Locale(tag);
    return language === "es" && region !== undefined && /^[A-Z]{2}$/.test(region);
  } catch {
    return false; // not a valid BCP 47 tag
  }
}

/**
 * The locale numbers and dates are formatted in. es-419 has one catalogue but no single format:
 * Mexico writes `1,234.56` and Argentina `1.234,56`. So in es-419 the browser's first Spanish tag
 * with a country decides. Messages still come from the es-419 catalogue.
 */
export function formattingLocale(locale: Locale, browser: readonly string[]): string {
  if (locale !== "es-419") return locale;
  return browser.find(isSpanishCountry) ?? locale;
}

function storedChoice(): string | null {
  try {
    return localStorage.getItem(LOCALE_STORAGE_KEY);
  } catch {
    return null; // storage can be unavailable (privacy modes); the browser language decides
  }
}

/** The locale to start with: the user's stored choice, else the browser's language. */
export function initialLocale(): Locale {
  return negotiateLocale(storedChoice(), navigator.languages);
}

export function storeLocale(locale: Locale): void {
  try {
    localStorage.setItem(LOCALE_STORAGE_KEY, locale);
  } catch {
    // Not stored: the choice still applies until the page is reloaded.
  }
}
