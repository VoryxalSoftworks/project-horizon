/**
 * The UI's languages and their message catalogues (10-frontend §5). pt-BR is the default and the
 * reference: every other catalogue has exactly its keys (catalogues.test.ts), and a message id that
 * is not in pt-BR does not type-check.
 */
import { isOneOf, LOCALE_STORAGE_KEY } from "@horizon/web-kit/i18n";

import en from "./en.json";
import es419 from "./es-419.json";
import ptBR from "./pt-BR.json";

export const LOCALES = ["pt-BR", "en", "es-419"] as const;
export type Locale = (typeof LOCALES)[number];
export const DEFAULT_LOCALE: Locale = "pt-BR";

/** Where the browser keeps a copy of the user's choice, for before the sign-in. The profile has the choice itself. */
export { LOCALE_STORAGE_KEY };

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
  return isOneOf(LOCALES, value);
}
