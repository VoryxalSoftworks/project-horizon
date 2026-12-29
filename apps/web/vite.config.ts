import tailwindcss from "@tailwindcss/vite";
import react from "@vitejs/plugin-react";
import { defineConfig } from "vitest/config";

import { apiContract } from "./contract.ts";

/** The local API (`make api`). 127.0.0.1, not localhost: localhost is unreliable on Windows. */
export const DEFAULT_API_URL = "http://127.0.0.1:8000";

/** Where the dev server sends `/api/*`; `HORIZON_API_URL` overrides the default. */
export function apiTarget(env: Record<string, string | undefined>): string {
  return env.HORIZON_API_URL ?? DEFAULT_API_URL;
}

export default defineConfig({
  plugins: [react(), tailwindcss(), apiContract()],
  // The app, and what runs inside Excel (src/excel): two pages of their own, which alone load Office.js.
  build: { rolldownOptions: { input: ["index.html", "excel/index.html", "excel/dialog.html"] } },
  server: {
    host: "127.0.0.1",
    proxy: {
      // `/api/healthz` reaches the API's `/healthz`, as through a deployed environment's gateway.
      "/api": {
        target: apiTarget(process.env),
        changeOrigin: true,
        ws: true, // `/api/v1/events`
        rewrite: (path) => path.replace(/^\/api/, ""),
      },
    },
  },
  test: {
    environment: "jsdom",
    setupFiles: ["./src/test/setup.ts"],
    restoreMocks: true,
    // CSS is not processed in tests, except `?raw` imports: the token tests read the CSS source.
    css: { include: [/\.css\?raw$/] },
  },
});
