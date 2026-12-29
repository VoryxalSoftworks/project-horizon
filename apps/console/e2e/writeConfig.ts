/** Writes the built app's `/config.json`, which a deployed environment's chart renders. */
import { writeFileSync } from "node:fs";

import { ISSUER } from "./environment.ts";

writeFileSync(new URL("../dist/config.json", import.meta.url), JSON.stringify({ issuer: ISSUER }));
