import { afterEach, describe, expect, it } from "vitest";

import { LOCALE_STORAGE_KEY, initialLocale, negotiateLocale } from "./locales";

describe("negotiateLocale", () => {
  it("a stored choice wins over the browser language", () => {
    expect(negotiateLocale("en", ["pt-BR"])).toBe("en");
    expect(negotiateLocale("pt-BR", ["en-US", "en"])).toBe("pt-BR");
  });

  it("without a stored choice, follows the first supported browser language", () => {
    expect(negotiateLocale(null, ["en-US", "pt-BR"])).toBe("en");
    expect(negotiateLocale(null, ["fr-FR", "pt-PT"])).toBe("pt-BR");
  });

  it("falls back to pt-BR for an unsupported language or a stored value it doesn't know", () => {
    expect(negotiateLocale(null, ["fr-FR", "de"])).toBe("pt-BR");
    expect(negotiateLocale(null, [])).toBe("pt-BR");
    expect(negotiateLocale("xx", ["fr"])).toBe("pt-BR");
  });
});

describe("initialLocale", () => {
  afterEach(() => {
    localStorage.clear();
  });

  it("reads the choice stored in local storage", () => {
    localStorage.setItem(LOCALE_STORAGE_KEY, "en");
    expect(initialLocale()).toBe("en");
    localStorage.setItem(LOCALE_STORAGE_KEY, "pt-BR");
    expect(initialLocale()).toBe("pt-BR");
  });
});
