import { formatters } from "@horizon/web-kit/lib";
import { createIntl } from "react-intl";
import { describe, expect, it } from "vitest";

import { catalogues, type Locale } from "../../i18n/locales";
import { differenceOf, missing, valueOf, type Measure } from "./comparison";
import { groupOf, result } from "./simulationFixtures";

const intlOf = (locale: Locale) => createIntl({ locale, messages: catalogues[locale] });
const pt = intlOf("pt-BR");

function difference(measure: Measure, amount: number | null, intl = pt) {
  const none = {
    cycle_service_level: null,
    fill_rate: null,
    average_inventory_value: null,
    orders: 0,
    stockout_days: 0,
  };
  return differenceOf(intl, measure, result({ against_current: { ...none, [measure]: amount } }));
}

describe("the measures of a policy in words", () => {
  it("writes each value as the language does", () => {
    const values = (locale: Locale) => {
      const format = formatters(intlOf(locale));
      return [
        valueOf(format, "cycle_service_level", result()),
        valueOf(format, "average_inventory_value", result()),
        valueOf(format, "orders", result({ orders: 12_345 })),
      ];
    };
    expect(values("pt-BR")).toEqual(["94,1%", "12.000,50", "12.345"]);
    expect(values("en")).toEqual(["94.1%", "12,000.50", "12,345"]);
    expect(valueOf(formatters(pt), "fill_rate", result({ fill_rate: null }))).toBeUndefined();
  });

  it("says a difference of shares in percentage points", () => {
    expect(difference("cycle_service_level", 0.021)).toEqual({
      short: "+2,1 p.p.",
      long: "2,1 pontos percentuais acima da política atual",
    });
    expect(difference("fill_rate", -0.021, intlOf("en"))).toEqual({
      short: "-2.1 pp",
      long: "2.1 percentage points below the current policy",
    });
    expect(difference("fill_rate", -0.021, intlOf("es-419"))?.long).toMatch(
      /^2[.,]1 puntos porcentuales por debajo de la política actual$/,
    );
  });

  it("says a difference of the other measures as a number", () => {
    expect(difference("average_inventory_value", -1500.25)).toEqual({
      short: "-1.500,25",
      long: "1.500,25 abaixo da política atual",
    });
    expect(difference("orders", 3)?.short).toBe("+3");
  });

  it("tells equal from almost equal", () => {
    expect(difference("fill_rate", 0)?.long).toBe("igual à atual");
    expect(difference("fill_rate", 1e-16)?.long).toBe("igual à atual"); // 0.3 - 0.1 - 0.2
    expect(difference("fill_rate", 0.0002)).toEqual({
      short: "menos de 0,1 p.p. de diferença",
      long: "menos de 0,1 ponto percentual de diferença da política atual",
    });
    expect(difference("average_inventory_value", 0.001)?.long).toBe(
      "menos de 0,01 de diferença da política atual",
    );
  });

  it("has no difference for the current policy, nor without a value", () => {
    expect(differenceOf(pt, "orders", result())).toBeUndefined();
    expect(difference("fill_rate", null)).toBeUndefined();
  });

  it("says why a value is missing", () => {
    const priced = groupOf({ unpriced: 0 });
    const free = groupOf({ item_locations: 3, unpriced: 3 });
    expect(missing(pt, "cycle_service_level", priced)).toBe("Sem recebimentos no período");
    expect(missing(pt, "fill_rate", free)).toBe("Sem custo unitário");
    expect(missing(pt, "fill_rate", priced)).toBe("Não há o que calcular");
  });
});
