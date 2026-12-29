import tailwindcss from "@tailwindcss/vite";
import react from "@vitejs/plugin-react";
import { defineConfig } from "vitest/config";

/** For the tests, and for Storybook, which reuses it. The package itself is never built: the apps compile its source. */
export default defineConfig({
  plugins: [react(), tailwindcss()],
  test: {
    environment: "jsdom",
    setupFiles: ["./src/testing/setup.ts"],
    restoreMocks: true,
    // CSS is not processed in tests, except `?raw` imports: the token tests read the CSS source.
    css: { include: [/\.css\?raw$/] },
  },
});
