import { createIntl } from "react-intl";
import { describe, expect, it } from "vitest";

import { formatters } from "./format";

const pt = formatters(createIntl({ locale: "pt-BR" }));
const en = formatters(createIntl({ locale: "en" }));

/** Intl separates the currency symbol with a no-break space; compare with plain spaces. */
const plain = (text: string) => text.replace(/[\u00a0\u202f]/g, " ");

describe("formatters", () => {
  it("numbers use the locale's separators", () => {
    expect(pt.number(1234.56)).toBe("1.234,56");
    expect(en.number(1234.56)).toBe("1,234.56");
    expect(plain(pt.number(0.125, { style: "percent", maximumFractionDigits: 1 }))).toBe("12,5%");
  });

  it("dates use the locale's order", () => {
    const date = new Date(2026, 11, 31);
    expect(pt.date(date)).toBe("31/12/2026");
    expect(en.date(date)).toBe("12/31/2026");
  });

  it("currency is BRL by default", () => {
    expect(plain(pt.currency(1234.56))).toBe("R$ 1.234,56");
    expect(plain(en.currency(1234.56))).toBe("R$1,234.56");
  });

  it("another currency can be named", () => {
    expect(plain(pt.currency(10, "USD"))).toBe("US$ 10,00");
    expect(plain(en.currency(10, "USD"))).toBe("$10.00");
  });

  it("Spanish follows the target country's separators and date order", () => {
    const es = (locale: string) => formatters(createIntl({ locale }));
    const date = new Date(2026, 11, 31);
    expect(es("es-419").number(1234.56)).toBe("1,234.56");
    expect(es("es-MX").number(1234.56)).toBe("1,234.56");
    expect(es("es-AR").number(1234.56)).toBe("1.234,56");
    expect(es("es-CO").number(1234.56)).toBe("1.234,56");
    expect(es("es-CL").number(1234.56)).toBe("1.234,56");
    expect(es("es-MX").date(date)).toBe("31/12/2026");
    expect(es("es-AR").date(date)).toBe("31/12/2026");
    expect(es("es-CL").date(date)).toBe("31-12-2026");
    expect(plain(es("es-AR").currency(1234.56))).toBe("BRL 1.234,56");
  });
});
