import { afterEach, describe, expect, it, vi } from "vitest";

import { getVersion } from "./client";

afterEach(() => {
  vi.unstubAllGlobals();
});

function stubFetch(respond: () => Promise<Response>) {
  const fetch = vi.fn<(request: Request) => Promise<Response>>(respond);
  vi.stubGlobal("fetch", fetch);
  return fetch;
}

describe("getVersion", () => {
  it("calls GET /api/version through the generated client", async () => {
    const fetch = stubFetch(() => Promise.resolve(Response.json({ version: "1.2.3" })));

    await expect(getVersion()).resolves.toBe("1.2.3");

    const request = fetch.mock.calls[0]?.[0];
    expect(request?.method).toBe("GET");
    expect(new URL(request?.url ?? "").pathname).toBe("/api/version");
  });

  it("is undefined when the API answers an error", async () => {
    stubFetch(() => Promise.resolve(Response.json({ title: "down" }, { status: 503 })));
    await expect(getVersion()).resolves.toBeUndefined();
  });

  it("is undefined when the API is unreachable", async () => {
    stubFetch(() => Promise.reject(new TypeError("fetch failed")));
    await expect(getVersion()).resolves.toBeUndefined();
  });
});
