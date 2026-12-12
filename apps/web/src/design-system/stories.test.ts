import { describe, expect, it } from "vitest";

const components = Object.keys(
  import.meta.glob(["./components/*.tsx", "!./components/*.{stories,test}.tsx"]),
);
const stories = new Set(Object.keys(import.meta.glob("./components/*.stories.tsx")));

describe("Storybook", () => {
  it("every component has a stories file", () => {
    expect(components.length).toBeGreaterThan(0);
    const missing = components.filter(
      (file) => !stories.has(file.replace(/\.tsx$/, ".stories.tsx")),
    );
    expect(missing).toEqual([]);
  });
});
