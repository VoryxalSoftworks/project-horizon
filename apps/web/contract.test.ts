// @vitest-environment node
import { readFileSync } from "node:fs";
import { fileURLToPath } from "node:url";

import { build, createServer, type Rolldown } from "vite";
import { describe, expect, it } from "vitest";

import { CONTRACT_FILE, readContract } from "./contract";

const configFile = fileURLToPath(new URL("./vite.config.ts", import.meta.url));
const root = fileURLToPath(new URL(".", import.meta.url));
const source = readFileSync(CONTRACT_FILE, "utf8");

describe("the published contract", () => {
  it("is api/openapi.yaml, byte for byte, in the build", async () => {
    const built = (await build({
      configFile,
      root,
      logLevel: "silent",
      build: { write: false },
    })) as Rolldown.RolldownOutput;
    const file = built.output.find((output) => output.fileName === "openapi.yaml");
    expect(file?.type).toBe("asset");
    const content = (file as Rolldown.OutputAsset).source;
    expect(Buffer.from(content).equals(readFileSync(CONTRACT_FILE))).toBe(true);
  }, 60_000);

  it("is served by the dev server too", async () => {
    const vite = await createServer({
      configFile,
      root,
      logLevel: "silent",
      server: { host: "127.0.0.1", port: 0 },
    });
    try {
      await vite.listen();
      const [url] = vite.resolvedUrls?.local ?? [];
      const response = await fetch(`${url ?? ""}openapi.yaml`);
      expect(response.headers.get("content-type")).toBe("application/yaml");
      expect(await response.text()).toBe(source);
    } finally {
      await vite.close();
    }
  }, 60_000);

  it("names what a key can be given, and every operation that needs it", () => {
    const contract = readContract(source);
    expect(contract.permissions).toEqual([
      "data.read",
      "data.ingest",
      "forecast_runs.start",
      "scim.provision",
    ]);
    const named = contract.operations.map(({ method, path }) => `${method} ${path}`);
    // Counted in the text, so an operation the reader misses is noticed.
    const declared = contract.permissions.flatMap((permission) =>
      source.split("\n").filter((line) => line.trim() === `x-permission: ${permission}`),
    );
    expect(named).toHaveLength(declared.length);
    expect(named).toContain("GET /v1/forecast-runs");
    expect(named).toContain("POST /v1/forecast-runs");
    expect(named).toContain("POST /v1/uploads");
    expect(named).not.toContain("POST /v1/api-keys");
    expect(named).not.toContain("POST /v1/invitations:accept");
  });
});
