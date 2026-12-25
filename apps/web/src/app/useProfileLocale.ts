import { useCallback, useLayoutEffect, useRef } from "react";

import { saveLocale } from "../api/client";
import { useAccount } from "../auth/AuthProvider";
import { useLocale } from "../i18n/I18nProvider";
import { isLocale, type Locale } from "../i18n/locales";

/**
 * The language on the signed-in user's profile: applied before the first paint after sign-in, and saved when they
 * change it. The browser's copy (`horizon.locale`) only gives the language until the profile is read.
 */
export function useProfileLocale(): { locale: Locale; changeLocale: (locale: Locale) => void } {
  const { me } = useAccount();
  const { locale, setLocale } = useLocale();
  const stored = me.locale;

  useLayoutEffect(() => {
    // The check also covers an API that does not send the field yet, or knows a language this build does not.
    if (stored !== null && isLocale(stored)) setLocale(stored);
  }, [stored, setLocale]);

  // One save at a time: arrow keys on the select change it in quick steps, and the last one must win.
  const saving = useRef(Promise.resolve());
  const changeLocale = useCallback(
    (next: Locale) => {
      setLocale(next);
      saving.current = saving.current.then(() => saveLocale(next));
    },
    [setLocale],
  );
  return { locale, changeLocale };
}
