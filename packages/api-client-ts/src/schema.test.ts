// @vitest-environment node
import { execFileSync } from "node:child_process";
import { mkdtempSync, readFileSync, rmSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { fileURLToPath } from "node:url";

import { expect, test } from "vitest";

const packageDir = fileURLToPath(new URL("..", import.meta.url));
const cli = join(packageDir, "node_modules/openapi-typescript/bin/cli.js");

test("matches openapi.yaml", { timeout: 30_000 }, () => {
  const out = mkdtempSync(join(tmpdir(), "api-client-"));
  try {
    const fresh = join(out, "schema.ts");
    execFileSync(process.execPath, [cli, "../../api/openapi.yaml", "-o", fresh], {
      cwd: packageDir,
      stdio: "pipe",
    });
    // Stale? Run `pnpm --filter @horizon/api-client-ts run generate`.
    expect(readFileSync(join(packageDir, "src/schema.ts"), "utf8")).toBe(
      readFileSync(fresh, "utf8"),
    );
  } finally {
    rmSync(out, { recursive: true, force: true });
  }
});
