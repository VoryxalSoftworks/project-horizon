import "@testing-library/jest-dom/vitest";
import { cleanup } from "@testing-library/react";
import { afterEach, beforeEach, vi } from "vitest";

// jsdom has no layout, so no ResizeObserver; Radix's positioned parts (Tooltip) need one to mount.
globalThis.ResizeObserver = class {
  observe() {}
  unobserve() {}
  disconnect() {}
};

// jsdom's own would look for a server. A test of what is live brings one that answers (test/socket.ts).
globalThis.WebSocket = class extends EventTarget {
  static readonly OPEN = 1;
  readyState = 0;
  send() {}
  close() {}
} as unknown as typeof WebSocket;

// jsdom brings an ArrayBuffer of its own, but WebCrypto is Node's: `digest() instanceof ArrayBuffer` must hold, as in
// a browser (oauth4webapi checks it).
const nodeBuffer = (await crypto.subtle.digest("SHA-256", new Uint8Array())).constructor;
globalThis.ArrayBuffer = nodeBuffer as ArrayBufferConstructor;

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
