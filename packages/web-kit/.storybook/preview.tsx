import { withThemeByDataAttribute } from "@storybook/addon-themes";
import type { Preview, ReactRenderer } from "@storybook/react-vite";

import "../src/styles.css";

const preview: Preview = {
  // A docs page with the props table for every component.
  tags: ["autodocs"],
  decorators: [
    // The toolbar switches data-theme on <html>, as lib/theme.ts does in the apps.
    withThemeByDataAttribute<ReactRenderer>({
      themes: { light: "light", dark: "dark" },
      defaultTheme: "light",
      attributeName: "data-theme",
    }),
  ],
  parameters: {
    // The a11y panel reports violations as errors; CI checks the same stories in a11y.test.tsx.
    a11y: { test: "error" },
    layout: "padded",
  },
};

export default preview;
