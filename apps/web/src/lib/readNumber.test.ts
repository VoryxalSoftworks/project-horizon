import { createIntl } from "react-intl";
import { describe, expect, it } from "vitest";

import { readNumber } from "./readNumber";

describe("a number that a person typed", () => {
  const read = (locale: string, text: string) =>
    readNumber(text, createIntl({ locale }).formatNumberToParts(12345.6));

  it.each([
    ["pt-BR", "72000", 72000],
    ["pt-BR", " 72.000 ", 72000],
    ["pt-BR", "1.234.567,89", 1234567.89],
    ["pt-BR", "0", 0],
    ["en", "1,234.5", 1234.5],
    ["en", "1.5", 1.5],
  ])("is read as %s writes it: %s", (locale, text, value) => {
    expect(read(locale, text)).toBe(value);
  });

  it.each([
    ["pt-BR", "1.5"], // one and a half, or a slip of fifteen hundred
    ["pt-BR", "0.500"], // a half, for who writes a point
    ["en", "0,500"],
    ["pt-BR", "12.34,5"],
    ["pt-BR", "1,234.5"],
    ["pt-BR", "-5"],
    ["pt-BR", ""],
    ["pt-BR", "+10%"],
    ["pt-BR", "1e5"],
    ["pt-BR", "9999999999999999"],
    ["en", "1,5"],
  ])("is never guessed in %s: %s", (locale, text) => {
    expect(read(locale, text)).toBeUndefined();
  });
});
