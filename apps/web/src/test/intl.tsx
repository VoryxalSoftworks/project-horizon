import type { ReactNode } from "react";
import { IntlProvider } from "react-intl";

import { catalogues, type Locale } from "../i18n/locales";

/** The catalogues, so tests find elements by the text users see. */
export const ptBR = catalogues["pt-BR"];
export const en = catalogues.en;

/** Wraps a component that reads messages, for tests that render it without the whole app. */
export function withIntl(ui: ReactNode, locale: Locale = "pt-BR") {
  return (
    <IntlProvider locale={locale} messages={catalogues[locale]}>
      {ui}
    </IntlProvider>
  );
}
