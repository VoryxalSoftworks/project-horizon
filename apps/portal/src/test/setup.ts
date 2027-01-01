import "@horizon/web-kit/testing/setup";

import { afterEach, beforeEach } from "vitest";

// The tests in the node environment (api/schema.test.ts, app/look.test.ts) have no page.
const hasPage = typeof window !== "undefined";

beforeEach(() => {
  if (hasPage) localStorage.setItem("horizon.locale", "pt-BR");
});

afterEach(() => {
  if (!hasPage) return;
  localStorage.clear();
  sessionStorage.clear();
  window.history.replaceState(null, "", "/");
});
