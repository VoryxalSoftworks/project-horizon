import "@testing-library/jest-dom/vitest";
import { cleanup } from "@testing-library/react";
import { afterEach, beforeEach, vi } from "vitest";

// jsdom has no layout, so no ResizeObserver; Radix's positioned parts (Tooltip) need one to mount.
globalThis.ResizeObserver = class {
  observe() {}
  unobserve() {}
  disconnect() {}
};

// Component tests make no requests: the API is unreachable unless a test stubs `fetch` with its own
// answer. Tests in the node environment (vite.config.test.ts) talk to their own local servers.
beforeEach(() => {
  if (typeof window !== "undefined") {
    vi.stubGlobal("fetch", () => Promise.reject(new TypeError("no network in component tests")));
  }
});

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});
