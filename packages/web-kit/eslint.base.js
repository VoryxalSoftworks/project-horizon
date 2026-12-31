// The ESLint flat config of the web apps and of this package (coding-standards §3): typescript-eslint with type
// information, React hooks rules, JSX accessibility (10-frontend §6), and eslint-config-prettier last so formatting is
// Prettier's job alone.
import js from "@eslint/js";
import { defineConfig } from "eslint/config";
import prettier from "eslint-config-prettier";
import jsxA11y from "eslint-plugin-jsx-a11y";
import reactHooks from "eslint-plugin-react-hooks";
import globals from "globals";
import tseslint from "typescript-eslint";

/** `useEffect` runs after the change is drawn: for a moment what had the focus is gone and nothing has it (#622). */
export const focusWithTheChange = {
  "no-restricted-syntax": [
    "error",
    {
      selector:
        "CallExpression[callee.name='useEffect'] CallExpression[callee.property.name='focus']",
      message:
        "Move the focus in useLayoutEffect, so that it comes with the change. If it has to wait, do it from the event and let the test wait with focused().",
    },
  ],
};

/** The rules for the package in `folder`; `more` are configs of its own. */
export function webConfig(folder, ignores, ...more) {
  return defineConfig(
    { ignores },
    js.configs.recommended,
    tseslint.configs.strictTypeChecked,
    {
      languageOptions: {
        globals: globals.browser,
        parserOptions: { projectService: true, tsconfigRootDir: folder },
      },
    },
    reactHooks.configs.flat.recommended,
    jsxA11y.flatConfigs.recommended,
    { rules: focusWithTheChange },
    ...more,
    {
      files: ["**/*.js"],
      extends: [tseslint.configs.disableTypeChecked],
      languageOptions: { globals: globals.node },
    },
    prettier,
  );
}
