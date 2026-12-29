/** Which of an app's languages to use (10-frontend §5). Each app has its own catalogues; the first locale is its default. */

/** Where the browser keeps a copy of the user's choice. */
export const LOCALE_STORAGE_KEY = "horizon.locale";

export type Locales<L extends string> = readonly [L, ...L[]];

export function isOneOf<L extends string>(locales: Locales<L>, value: string): value is L {
  return (locales as readonly string[]).includes(value);
}

/** The supported locale for a BCP 47 tag: the same tag, else the same language ("pt-PT" → pt-BR). */
function supported<L extends string>(locales: Locales<L>, tag: string): L | undefined {
  const exact = locales.find((locale) => locale.toLowerCase() === tag.toLowerCase());
  if (exact !== undefined) return exact;
  const language = tag.split("-")[0]?.toLowerCase();
  return locales.find((locale) => locale.split("-")[0]?.toLowerCase() === language);
}

/** The stored choice if it is supported, else the first supported browser language, else the app's default. */
export function negotiateLocale<L extends string>(
  locales: Locales<L>,
  stored: string | null,
  browser: readonly string[],
): L {
  if (stored !== null && isOneOf(locales, stored)) return stored;
  for (const tag of browser) {
    const locale = supported(locales, tag);
    if (locale !== undefined) return locale;
  }
  return locales[0];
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
export function formattingLocale(locale: string, browser: readonly string[]): string {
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
export function initialLocale<L extends string>(locales: Locales<L>): L {
  return negotiateLocale(locales, storedChoice(), navigator.languages);
}

export function storeLocale(locale: string): void {
  try {
    localStorage.setItem(LOCALE_STORAGE_KEY, locale);
  } catch {
    // Not stored: the choice still applies until the page is reloaded.
  }
}
