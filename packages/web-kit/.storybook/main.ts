import type { StorybookConfig } from "@storybook/react-vite";

/** Storybook documents the design system (10-frontend §2); it reuses vite.config.ts (Tailwind, React). */
const config: StorybookConfig = {
  stories: ["../src/**/*.stories.tsx"],
  addons: ["@storybook/addon-docs", "@storybook/addon-a11y", "@storybook/addon-themes"],
  framework: "@storybook/react-vite",
  core: { disableTelemetry: true },
};

export default config;
