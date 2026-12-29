import { describe, expect, it } from "vitest";

import tokens from "./tokens.css?raw";

/** The custom properties declared in the block that starts with `selector {`. */
function block(selector: string): Map<string, string> {
  const start = tokens.indexOf(`${selector} {`);
  expect(start, `tokens.css has no ${selector} block`).toBeGreaterThanOrEqual(0);
  const body = tokens.slice(start, tokens.indexOf("}", start));
  return new Map(
    [...body.matchAll(/(--hz-[\w-]+):\s*([^;]+);/g)].map((m) => [m[1] ?? "", (m[2] ?? "").trim()]),
  );
}

const themes = { light: block(":root"), dark: block('[data-theme="dark"]') };

function luminance(hex: string): number {
  const [r, g, b] = [1, 3, 5].map((i) => {
    const c = parseInt(hex.slice(i, i + 2), 16) / 255;
    return c <= 0.04045 ? c / 12.92 : ((c + 0.055) / 1.055) ** 2.4;
  }) as [number, number, number];
  return 0.2126 * r + 0.7152 * g + 0.0722 * b;
}

function contrast(a: string, b: string): number {
  const [hi, lo] = [luminance(a), luminance(b)].sort((x, y) => y - x) as [number, number];
  return (hi + 0.05) / (lo + 0.05);
}

// WCAG 2.2 AA: 4.5:1 for text (1.4.3), 3:1 for control boundaries and focus indicators (1.4.11).
const TEXT = ["fg", "fg-muted", "accent", "danger", "success", "warning"];
const BACKGROUNDS = ["surface", "surface-raised"];
const PAIRS: [string, string, number][] = [
  ...TEXT.flatMap((fg) => BACKGROUNDS.map((bg): [string, string, number] => [fg, bg, 4.5])),
  ["on-accent", "accent", 4.5],
  ["on-accent", "accent-hover", 4.5],
  ["on-danger", "danger", 4.5],
  ["on-danger", "danger-hover", 4.5],
  ...["line", "focus"].flatMap((ui) =>
    BACKGROUNDS.map((bg): [string, string, number] => [ui, bg, 3]),
  ),
];

describe("design tokens", () => {
  it("both themes define the same tokens", () => {
    expect([...themes.dark.keys()].sort()).toEqual([...themes.light.keys()].sort());
    expect(themes.light.size).toBeGreaterThan(0);
  });

  it("maps every token to a Tailwind colour", () => {
    for (const name of themes.light.keys()) {
      expect(tokens).toContain(`--color-${name.slice("--hz-".length)}: var(${name});`);
    }
  });

  it.each(Object.entries(themes))(
    "text and background pairs meet WCAG AA in the %s theme",
    (_, values) => {
      for (const [fg, bg, minimum] of PAIRS) {
        const a = values.get(`--hz-${fg}`) ?? "";
        const b = values.get(`--hz-${bg}`) ?? "";
        expect(a && b, `--hz-${fg} or --hz-${bg} is missing`).toBeTruthy();
        expect(contrast(a, b), `${fg} on ${bg}`).toBeGreaterThanOrEqual(minimum);
      }
    },
  );

  it("no hard-coded colours outside tokens.css", () => {
    const sources = import.meta.glob(["/src/**/*.{ts,tsx,css}", "!/src/**/*.test.{ts,tsx}"], {
      query: "?raw",
      import: "default",
      eager: true,
    });
    const colour =
      /#[0-9a-f]{3,8}\b|\b(?:rgba?|hsla?|oklch|oklab)\(|-(?:slate|gray|zinc|neutral|stone|red|orange|amber|yellow|lime|green|emerald|teal|cyan|sky|blue|indigo|violet|purple|fuchsia|pink|rose)-\d{2,3}\b/i;
    const offenders = Object.entries(sources)
      .filter(([path]) => !path.endsWith("/design-system/tokens.css"))
      .filter(([, source]) => colour.test(source))
      .map(([path]) => path);
    expect(offenders).toEqual([]);
    expect(Object.keys(sources).length).toBeGreaterThan(1);
  });
});
