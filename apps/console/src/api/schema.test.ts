// @vitest-environment node
import { execFileSync } from "node:child_process";
import { mkdtempSync, readFileSync, rmSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { fileURLToPath } from "node:url";

import { expect, test } from "vitest";

const app = fileURLToPath(new URL("../..", import.meta.url));

test("matches console.openapi.yaml", { timeout: 30_000 }, () => {
  const out = mkdtempSync(join(tmpdir(), "console-client-"));
  try {
    const fresh = join(out, "schema.ts");
    const cli = join(app, "node_modules/openapi-typescript/bin/cli.js");
    execFileSync(process.execPath, [cli, "../../api/console.openapi.yaml", "-o", fresh], {
      cwd: app,
      stdio: "pipe",
    });
    // Stale? Run `pnpm --filter @horizon/console run generate`.
    expect(readFileSync(join(app, "src/api/schema.ts"), "utf8")).toBe(readFileSync(fresh, "utf8"));
  } finally {
    rmSync(out, { recursive: true, force: true });
  }
});
