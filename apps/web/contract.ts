import { readFileSync } from "node:fs";
import { fileURLToPath } from "node:url";

import type { Plugin } from "vite";
import { parse } from "yaml";

import type { ApiContract, Operation } from "./src/features/developers/contract";

/** The API's contract, as the repository commits it (09-api-design §1). */
export const CONTRACT_FILE = fileURLToPath(new URL("../../api/openapi.yaml", import.meta.url));
/** Where the app serves it, next to the developer portal. */
export const CONTRACT_PATH = "openapi.yaml";
const MODULE = "virtual:api-contract";
const RESOLVED = `\0${MODULE}`;
const METHODS = ["get", "post", "put", "patch", "delete"] as const;

interface Document {
  info: { version: string };
  paths: Record<
    string,
    Partial<
      Record<
        (typeof METHODS)[number],
        { summary: string; "x-permission"?: string; responses: object }
      >
    >
  >;
  components: {
    schemas: { ApiKeyIn: { properties: { permissions: { items: { enum: string[] } } } } };
  };
}

/** What the portal shows of the contract: the operations an API key can be given, by the permission each needs. */
export function readContract(source: string): ApiContract {
  const document = parse(source) as Document;
  const permissions = document.components.schemas.ApiKeyIn.properties.permissions.items.enum;
  const statuses = new Set<string>();
  const operations: Operation[] = Object.entries(document.paths).flatMap(([path, item]) =>
    METHODS.flatMap((method) => {
      const operation = item[method];
      const permission = operation?.["x-permission"];
      if (operation === undefined || permission === undefined) return [];
      if (!permissions.includes(permission)) return [];
      for (const status of Object.keys(operation.responses))
        if (/^[45]/.test(status)) statuses.add(status);
      return [{ method: method.toUpperCase(), path, summary: operation.summary, permission }];
    }),
  );
  return {
    version: document.info.version,
    permissions,
    operations,
    errorStatuses: [...statuses].sort(),
  };
}

/** Serves `api/openapi.yaml` at `/openapi.yaml`, and gives the portal its operations as `virtual:api-contract`. */
export function apiContract(): Plugin {
  return {
    name: "horizon:api-contract",
    resolveId: (id) => (id === MODULE ? RESOLVED : undefined),
    load(id) {
      if (id !== RESOLVED) return undefined;
      this.addWatchFile(CONTRACT_FILE);
      return `export default ${JSON.stringify(readContract(readFileSync(CONTRACT_FILE, "utf8")))};`;
    },
    configureServer(server) {
      server.middlewares.use(`/${CONTRACT_PATH}`, (_request, response) => {
        response.setHeader("Content-Type", "application/yaml");
        response.end(readFileSync(CONTRACT_FILE));
      });
    },
    generateBundle() {
      this.emitFile({
        type: "asset",
        fileName: CONTRACT_PATH,
        source: readFileSync(CONTRACT_FILE),
      });
    },
  };
}
