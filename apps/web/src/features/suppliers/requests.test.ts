import { ApiError } from "@horizon/web-kit/lib";
import { renderHook } from "@testing-library/react";
import { expect, it } from "vitest";

import { useOnce } from "./requests";

it("keeps the key while the first request is still being done, and not after a refusal", async () => {
  const { result } = renderHook(() => useOnce());
  const keys: string[] = [];
  const ask = (code: string) =>
    result.current("the same", (key) => {
      keys.push(key);
      return Promise.reject(new ApiError(code));
    });
  for (const code of ["unexpected", "idempotency_key_in_use", "supplier_code_taken", "unexpected"])
    await expect(ask(code)).rejects.toThrow(code);
  expect(keys[1]).toBe(keys[0]);
  expect(keys[2]).toBe(keys[0]);
  expect(keys[3]).not.toBe(keys[0]);
});
