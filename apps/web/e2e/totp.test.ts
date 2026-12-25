// @vitest-environment node
import { expect, it } from "vitest";

import { totp } from "./totp.ts";

const DIGITS = "GEZDGNBVGY3TQOJQ".repeat(2); // "12345678901234567890" in base32: RFC 6238, appendix B

it.each([
  [59, "287082"],
  [1111111109, "081804"],
  [20000000000, "353130"],
])("makes the code of second %i", (second, code) => {
  expect(totp(DIGITS, second * 1000)).toBe(code);
});

it("refuses a secret that is not base32", () => {
  expect(() => totp("not base32!")).toThrow("base32");
});
