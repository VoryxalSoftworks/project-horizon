import tailwindcss from "@tailwindcss/vite";
import react from "@vitejs/plugin-react";
import { defineConfig } from "vitest/config";

import { ISSUER } from "./e2e/environment.ts";

/** The portal's service on this computer. 127.0.0.1, not localhost: localhost is unreliable on Windows. */
const service = process.env.HORIZON_PORTAL_URL ?? "http://127.0.0.1:8003";
const proxy = { "/portal/": { target: service, changeOrigin: true } };

/**
 * What a deployed portal will send with its pages: scripts and requests to its own origin only, and the identity
 * provider's. The end-to-end test runs the build under it, so the app cannot come to need more unnoticed.
 */
const provider = new URL(ISSUER).origin;
const policy = [
  "default-src 'self'",
  "script-src 'self'",
  `connect-src 'self' ${provider}`,
  `form-action 'self' ${provider}`,
  "frame-ancestors 'none'",
  "base-uri 'none'",
  "object-src 'none'",
].join("; ");

export default defineConfig({
  plugins: [react(), tailwindcss()],
  // The realm `horizon-suppliers` sends people back to this port only. Nothing but this computer reaches it.
  server: { host: "127.0.0.1", port: 5175, strictPort: true, proxy },
  preview: {
    host: "127.0.0.1",
    port: 5175,
    strictPort: true,
    proxy,
    headers: { "Content-Security-Policy": policy },
  },
  test: {
    environment: "jsdom",
    setupFiles: ["./src/test/setup.ts"],
    restoreMocks: true,
  },
});
