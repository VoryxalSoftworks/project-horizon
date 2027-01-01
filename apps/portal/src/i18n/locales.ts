/**
 * The portal's languages: those an invitation is written in. pt-BR is the default and the reference: the other
 * catalogues have exactly its keys (catalogues.test.ts).
 */
import en from "./en.json";
import es419 from "./es-419.json";
import ptBR from "./pt-BR.json";

export const LOCALES = ["pt-BR", "en", "es-419"] as const;
export type Locale = (typeof LOCALES)[number];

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

/** The words for a problem `code` of the portal's service, or the general ones for a code this app does not know. */
export function errorText(code: string): MessageId {
  const id = `error.${code}`;
  return id in ptBR ? (id as MessageId) : "error.generic";
}
