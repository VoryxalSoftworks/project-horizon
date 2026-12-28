import { afterEach, describe, expect, it } from "vitest";

import { LOCALE_STORAGE_KEY, formattingLocale, initialLocale, negotiateLocale } from "./locales";

const LOCALES = ["pt-BR", "en", "es-419"] as const;

describe("negotiateLocale", () => {
  it("a stored choice wins over the browser language", () => {
    expect(negotiateLocale(LOCALES, "en", ["pt-BR"])).toBe("en");
    expect(negotiateLocale(LOCALES, "pt-BR", ["en-US", "en"])).toBe("pt-BR");
  });

  it("without a stored choice, follows the first supported browser language", () => {
    expect(negotiateLocale(LOCALES, null, ["en-US", "pt-BR"])).toBe("en");
    expect(negotiateLocale(LOCALES, null, ["fr-FR", "pt-PT"])).toBe("pt-BR");
  });

  it("maps any Spanish tag to es-419", () => {
    expect(negotiateLocale(LOCALES, null, ["es"])).toBe("es-419");
    expect(negotiateLocale(LOCALES, null, ["es-MX"])).toBe("es-419");
    expect(negotiateLocale(LOCALES, null, ["es-AR", "en"])).toBe("es-419");
    expect(negotiateLocale(LOCALES, "es-419", ["pt-BR"])).toBe("es-419");
  });

  it("falls back to pt-BR for an unsupported language or a stored value it doesn't know", () => {
    expect(negotiateLocale(LOCALES, null, ["fr-FR", "de"])).toBe("pt-BR");
    expect(negotiateLocale(LOCALES, null, [])).toBe("pt-BR");
    expect(negotiateLocale(LOCALES, "xx", ["fr"])).toBe("pt-BR");
  });
});

describe("formattingLocale", () => {
  it("in es-419, numbers and dates follow the browser's Spanish-speaking country", () => {
    expect(formattingLocale("es-419", ["es-AR"])).toBe("es-AR");
    expect(formattingLocale("es-419", ["en-US", "es-CO", "es-MX"])).toBe("es-CO");
  });

  it("in es-419 without a Spanish-speaking country, uses es-419", () => {
    expect(formattingLocale("es-419", ["es"])).toBe("es-419");
    expect(formattingLocale("es-419", ["en-US", "pt-BR"])).toBe("es-419");
    expect(formattingLocale("es-419", [])).toBe("es-419");
  });

  it("leaves pt-BR and en as they are", () => {
    expect(formattingLocale("pt-BR", ["pt-PT", "es-AR"])).toBe("pt-BR");
    expect(formattingLocale("en", ["en-GB", "es-AR"])).toBe("en");
  });
});

describe("initialLocale", () => {
  afterEach(() => {
    localStorage.clear();
  });

  it("reads the choice stored in local storage", () => {
    localStorage.setItem(LOCALE_STORAGE_KEY, "en");
    expect(initialLocale(LOCALES)).toBe("en");
    localStorage.setItem(LOCALE_STORAGE_KEY, "pt-BR");
    expect(initialLocale(LOCALES)).toBe("pt-BR");
  });
});
