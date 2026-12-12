import { composeStories } from "@storybook/react-vite";
import { render } from "@testing-library/react";
import axe from "axe-core";
import type { ComponentType } from "react";
import { afterEach, describe, expect, it } from "vitest";

const modules = import.meta.glob<Parameters<typeof composeStories>[0]>(
  "./components/*.stories.tsx",
  {
    eager: true,
  },
);

/** Every story of every component, named "Button Primary" and so on. */
const stories = Object.entries(modules).flatMap(([file, module]) => {
  const component = file.slice("./components/".length, -".stories.tsx".length);
  const composed = composeStories(module) as Record<string, ComponentType>;
  return Object.entries(composed).map(([name, Story]) => [`${component} ${name}`, Story] as const);
});

/** WCAG 2.2 A and AA rules. Contrast is checked on the tokens instead: jsdom computes no colours. */
async function violations(): Promise<string[]> {
  const result = await axe.run(document.body, {
    runOnly: { type: "tag", values: ["wcag2a", "wcag2aa", "wcag21a", "wcag21aa", "wcag22aa"] },
    rules: { "color-contrast": { enabled: false } },
  });
  return result.violations.map((v) => `${v.id}: ${v.nodes.map((n) => n.html).join(", ")}`);
}

afterEach(() => {
  document.documentElement.removeAttribute("data-theme");
});

describe("accessibility", () => {
  it("finds stories to check", () => {
    expect(stories.length).toBeGreaterThan(0);
  });

  describe.each(["light", "dark"])("%s theme", (theme) => {
    it.each(stories)("%s has no axe violations", async (_, Story) => {
      document.documentElement.dataset.theme = theme;
      render(<Story />);
      expect(await violations()).toEqual([]);
    });
  });
});
