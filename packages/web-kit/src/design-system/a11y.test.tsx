import { composeStories } from "@storybook/react-vite";
import { render } from "@testing-library/react";
import type { ComponentType } from "react";
import { afterEach, describe, expect, it } from "vitest";

import { axeViolations } from "../testing/axe";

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

afterEach(() => {
  document.documentElement.removeAttribute("data-theme");
});

describe("accessibility", () => {
  it("finds stories to check", () => {
    expect(stories.length).toBeGreaterThan(0);
  });

  // Both themes: proves every story renders under each data-theme. Contrast per theme is in tokens.test.ts.
  describe.each(["light", "dark"])("%s theme", (theme) => {
    it.each(stories)("%s has no axe violations", async (_, Story) => {
      document.documentElement.dataset.theme = theme;
      render(<Story />);
      expect(await axeViolations()).toEqual([]);
    });
  });
});
