import axe from "axe-core";

/**
 * axe-core's WCAG 2.2 A and AA rules on the whole document (portals included), as "rule: nodes"
 * strings. Contrast is off: jsdom computes no colours, so tokens.test.ts checks the token pairs.
 */
export async function axeViolations(): Promise<string[]> {
  const result = await axe.run(document.body, {
    runOnly: { type: "tag", values: ["wcag2a", "wcag2aa", "wcag21a", "wcag21aa", "wcag22aa"] },
    rules: { "color-contrast": { enabled: false } },
  });
  return result.violations.map((v) => `${v.id}: ${v.nodes.map((n) => n.html).join(", ")}`);
}
