import { webConfig } from "@horizon/web-kit/eslint";

export default webConfig(import.meta.dirname, [
  "dist",
  "coverage",
  "test-results",
  "src/api/schema.ts",
]);
