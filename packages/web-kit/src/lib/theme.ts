import { useCallback, useEffect, useState } from "react";

import type { ThemeChoice } from "../design-system";

export type Theme = "light" | "dark";

export const THEME_STORAGE_KEY = "horizon.theme";
const DARK_QUERY = "(prefers-color-scheme: dark)";

function isThemeChoice(value: unknown): value is ThemeChoice {
  return value === "light" || value === "dark" || value === "system";
}

/** The saved choice; "system" when there is none or storage is unavailable. */
export function storedThemeChoice(): ThemeChoice {
  try {
    const value = localStorage.getItem(THEME_STORAGE_KEY);
    return isThemeChoice(value) ? value : "system";
  } catch {
    return "system";
  }
}

function systemMedia(): MediaQueryList | undefined {
  return typeof window.matchMedia === "function" ? window.matchMedia(DARK_QUERY) : undefined;
}

/** Sets `data-theme` on `<html>`, which selects the token values (design-system/tokens.css). */
export function applyTheme(choice: ThemeChoice): Theme {
  const theme: Theme = choice === "system" ? (systemMedia()?.matches ? "dark" : "light") : choice;
  document.documentElement.dataset.theme = theme;
  return theme;
}

/** The user's theme choice: applied to the page, saved, and following the system when it is "system". */
export function useTheme() {
  const [choice, setChoiceState] = useState<ThemeChoice>(storedThemeChoice);

  useEffect(() => {
    applyTheme(choice);
    const media = choice === "system" ? systemMedia() : undefined;
    if (media === undefined) return;
    const follow = () => {
      applyTheme("system");
    };
    media.addEventListener("change", follow);
    return () => {
      media.removeEventListener("change", follow);
    };
  }, [choice]);

  const setChoice = useCallback((next: ThemeChoice) => {
    try {
      localStorage.setItem(THEME_STORAGE_KEY, next);
    } catch {
      // Storage can be unavailable (private mode); the choice still applies to this visit.
    }
    setChoiceState(next);
  }, []);

  return { choice, setChoice };
}
