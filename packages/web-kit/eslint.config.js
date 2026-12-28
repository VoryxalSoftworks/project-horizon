import storybook from "eslint-plugin-storybook";

import { webConfig } from "./eslint.base.js";

export default webConfig(
  import.meta.dirname,
  ["coverage", "storybook-static"],
  storybook.configs["flat/recommended"],
);
