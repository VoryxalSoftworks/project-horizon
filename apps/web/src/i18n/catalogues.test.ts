import { parse } from "@formatjs/icu-messageformat-parser";
import { describe, expect, it } from "vitest";

import { DEFAULT_LOCALE, LOCALES, catalogues } from "./locales";

const reference = Object.keys(catalogues[DEFAULT_LOCALE]).sort();

describe("message catalogues", () => {
  it.each(LOCALES)("%s has exactly the pt-BR keys", (locale) => {
    expect(Object.keys(catalogues[locale]).sort()).toEqual(reference);
  });

  it.each(LOCALES)("every %s message is valid ICU and not empty", (locale) => {
    for (const [id, message] of Object.entries(catalogues[locale])) {
      expect(message.trim(), id).not.toBe("");
      expect(() => parse(message), id).not.toThrow();
    }
  });
});
