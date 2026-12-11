// @vitest-environment node
import { once } from "node:events";
import { createServer as createHttpServer, type IncomingMessage } from "node:http";
import { createServer as createNetServer, type AddressInfo } from "node:net";
import { fileURLToPath } from "node:url";

import { createServer, type ViteDevServer } from "vite";
import { afterEach, describe, expect, it } from "vitest";

import { DEFAULT_API_URL, apiTarget } from "./vite.config";

const configFile = fileURLToPath(new URL("./vite.config.ts", import.meta.url));

async function freePort(): Promise<number> {
  const probe = createNetServer().listen(0, "127.0.0.1");
  await once(probe, "listening");
  const { port } = probe.address() as AddressInfo;
  probe.close();
  await once(probe, "close");
  return port;
}

const cleanups: (() => Promise<void>)[] = [];

afterEach(async () => {
  while (cleanups.length > 0) await cleanups.pop()?.();
  delete process.env.HORIZON_API_URL;
});

describe("dev server", () => {
  it("proxies /api to the local API", async () => {
    // A stub stands in for the API: it records what reaches it.
    const seen: string[] = [];
    const api = createHttpServer((req: IncomingMessage, res) => {
      seen.push(req.url ?? "");
      res.setHeader("content-type", "application/json");
      res.end(JSON.stringify({ status: "ok" }));
    }).listen(0, "127.0.0.1");
    await once(api, "listening");
    cleanups.push(async () => {
      api.close();
      await once(api, "close");
    });
    process.env.HORIZON_API_URL = `http://127.0.0.1:${String((api.address() as AddressInfo).port)}`;

    const port = await freePort();
    const vite: ViteDevServer = await createServer({
      configFile,
      logLevel: "silent",
      server: { host: "127.0.0.1", port, strictPort: true },
    });
    cleanups.push(() => vite.close());
    await vite.listen();

    const response = await fetch(`http://127.0.0.1:${String(port)}/api/healthz`);

    expect(response.status).toBe(200);
    expect(await response.json()).toEqual({ status: "ok" });
    expect(seen).toEqual(["/healthz"]);
  });

  it("targets the API on 127.0.0.1:8000 by default", () => {
    expect(DEFAULT_API_URL).toBe("http://127.0.0.1:8000");
    expect(apiTarget({})).toBe(DEFAULT_API_URL);
    expect(apiTarget({ HORIZON_API_URL: "http://127.0.0.1:9000" })).toBe("http://127.0.0.1:9000");
  });
});
