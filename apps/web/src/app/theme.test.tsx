import { act, renderHook } from "@testing-library/react";
import { afterEach, describe, expect, it } from "vitest";

import { THEME_STORAGE_KEY, useTheme } from "./theme";

/** A `prefers-color-scheme: dark` query the test can flip. */
function stubSystemTheme(dark: boolean) {
  const listeners = new Set<() => void>();
  const media = {
    matches: dark,
    addEventListener: (_: string, listener: () => void) => listeners.add(listener),
    removeEventListener: (_: string, listener: () => void) => listeners.delete(listener),
  };
  Object.defineProperty(window, "matchMedia", { configurable: true, value: () => media });
  return (next: boolean) => {
    media.matches = next;
    listeners.forEach((listener) => {
      listener();
    });
  };
}

const theme = () => document.documentElement.dataset.theme;

afterEach(() => {
  Reflect.deleteProperty(window, "matchMedia");
  localStorage.clear();
  document.documentElement.removeAttribute("data-theme");
});

describe("useTheme", () => {
  it("toggle sets data-theme and remembers the choice", () => {
    stubSystemTheme(false);
    const first = renderHook(() => useTheme());
    expect(first.result.current.choice).toBe("system");
    expect(theme()).toBe("light");

    act(() => {
      first.result.current.setChoice("dark");
    });
    expect(theme()).toBe("dark");
    expect(localStorage.getItem(THEME_STORAGE_KEY)).toBe("dark");
    first.unmount();

    const second = renderHook(() => useTheme());
    expect(second.result.current.choice).toBe("dark");
    expect(theme()).toBe("dark");
  });

  it("system follows prefers-color-scheme", () => {
    const setSystemDark = stubSystemTheme(true);
    renderHook(() => useTheme());
    expect(theme()).toBe("dark");

    act(() => {
      setSystemDark(false);
    });
    expect(theme()).toBe("light");
  });

  it("an explicit choice ignores the system setting", () => {
    const setSystemDark = stubSystemTheme(false);
    localStorage.setItem(THEME_STORAGE_KEY, "light");
    renderHook(() => useTheme());
    act(() => {
      setSystemDark(true);
    });
    expect(theme()).toBe("light");
  });

  it("works without matchMedia and ignores unknown stored values", () => {
    localStorage.setItem(THEME_STORAGE_KEY, "sepia");
    const { result } = renderHook(() => useTheme());
    expect(result.current.choice).toBe("system");
    expect(theme()).toBe("light");
  });
});
