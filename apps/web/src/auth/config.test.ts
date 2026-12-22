import { describe, expect, it, vi } from "vitest";

import { LOCAL_ISSUER, loadConfig } from "./config";

describe("loadConfig", () => {
  it("is the local Keycloak in the dev server, without a request", async () => {
    await expect(loadConfig(true)).resolves.toEqual({ issuer: LOCAL_ISSUER });
  });

  it("reads the environment's issuer from /config.json", async () => {
    const issuer = "https://id.example.com/realms/horizon";
    const fetch = vi.fn((url: string) => {
      expect(url).toBe("/config.json");
      return Promise.resolve(Response.json({ issuer }));
    });
    vi.stubGlobal("fetch", fetch);
    await expect(loadConfig(false)).resolves.toEqual({ issuer });
  });

  it.each([
    ["no issuer", () => Response.json({ issuer: "" })],
    ["the app's page, which the server answers for a missing file", () => new Response("<html>")],
    ["not found", () => new Response(null, { status: 404 })],
  ])("is not configured with %s", async (_, answer) => {
    vi.stubGlobal("fetch", () => Promise.resolve(answer()));
    await expect(loadConfig(false)).rejects.toMatchObject({ reason: "not_configured" });
  });

  it.each([
    ["the network fails", () => Promise.reject(new TypeError("fetch failed"))],
    ["the server fails", () => Promise.resolve(new Response(null, { status: 503 }))],
  ])("is unreachable when %s", async (_, answer) => {
    vi.stubGlobal("fetch", answer);
    await expect(loadConfig(false)).rejects.toMatchObject({ reason: "unreachable" });
  });
});
