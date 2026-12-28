/**
 * The console's languages: those of its realm, `horizon-platform`, whose sign-in pages people see first. pt-BR is the
 * default and the reference: the other catalogue has exactly its keys (catalogues.test.ts).
 */
import en from "./en.json";
import ptBR from "./pt-BR.json";

export const LOCALES = ["pt-BR", "en"] as const;
export type Locale = (typeof LOCALES)[number];

export type MessageId = keyof typeof ptBR;
export const catalogues: Record<Locale, Record<MessageId, string>> = { "pt-BR": ptBR, en };

declare global {
  // react-intl reads the allowed message ids from here, so `formatMessage({ id })` is checked.
  // eslint-disable-next-line @typescript-eslint/no-namespace
  namespace FormatjsIntl {
    interface Message {
      ids: MessageId;
    }
  }
}

/** The message `prefix.name`, for a name that the console's service gave; undefined for one this app does not know. */
export function known(prefix: string, name: string): MessageId | undefined {
  const id = `${prefix}.${name}`;
  return id in ptBR ? (id as MessageId) : undefined;
}
