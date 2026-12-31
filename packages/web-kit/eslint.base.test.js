import { Linter } from "eslint";
import { describe, expect, it } from "vitest";

import { focusWithTheChange } from "./eslint.base.js";

const found = (code) => new Linter().verify(code, { rules: focusWithTheChange });

describe("the rule on moving the focus (#622)", () => {
  it.each([
    "useEffect(() => { line.current?.focus(); }, [text]);",
    "useEffect(() => { if (text) form.current.querySelector('p').focus(); });",
  ])("refuses %s", (code) => {
    expect(found(code)).toHaveLength(1);
  });

  it.each([
    "useLayoutEffect(() => { line.current?.focus(); }, [text]);",
    "const close = () => { requestAnimationFrame(() => opener.current?.focus()); };",
    "useEffect(() => { load(); }, []);",
  ])("takes %s", (code) => {
    expect(found(code)).toEqual([]);
  });
});
