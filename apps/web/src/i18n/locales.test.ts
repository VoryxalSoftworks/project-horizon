import { afterEach, describe, expect, it } from "vitest";

import { LOCALE_STORAGE_KEY, formattingLocale, initialLocale, negotiateLocale } from "./locales";

describe("negotiateLocale", () => {
  it("a stored choice wins over the browser language", () => {
    expect(negotiateLocale("en", ["pt-BR"])).toBe("en");
    expect(negotiateLocale("pt-BR", ["en-US", "en"])).toBe("pt-BR");
  });

  it("without a stored choice, follows the first supported browser language", () => {
    expect(negotiateLocale(null, ["en-US", "pt-BR"])).toBe("en");
    expect(negotiateLocale(null, ["fr-FR", "pt-PT"])).toBe("pt-BR");
  });

  it("maps any Spanish tag to es-419", () => {
    expect(negotiateLocale(null, ["es"])).toBe("es-419");
    expect(negotiateLocale(null, ["es-MX"])).toBe("es-419");
    expect(negotiateLocale(null, ["es-AR", "en"])).toBe("es-419");
    expect(negotiateLocale("es-419", ["pt-BR"])).toBe("es-419");
  });

  it("falls back to pt-BR for an unsupported language or a stored value it doesn't know", () => {
    expect(negotiateLocale(null, ["fr-FR", "de"])).toBe("pt-BR");
    expect(negotiateLocale(null, [])).toBe("pt-BR");
    expect(negotiateLocale("xx", ["fr"])).toBe("pt-BR");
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
    expect(initialLocale()).toBe("en");
    localStorage.setItem(LOCALE_STORAGE_KEY, "pt-BR");
    expect(initialLocale()).toBe("pt-BR");
  });
});
