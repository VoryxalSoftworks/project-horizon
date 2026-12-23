import { act, renderHook, waitFor } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";

import { ApiError, type Page } from "./apiError";
import { usePages } from "./usePages";

function deferred<T>() {
  let resolve!: (value: T) => void;
  let reject!: (error: unknown) => void;
  const promise = new Promise<T>((yes, no) => {
    resolve = yes;
    reject = no;
  });
  return { promise, resolve, reject };
}

describe("usePages", () => {
  it("drops a later page that belongs to an earlier start, even when the key comes back", async () => {
    const late = deferred<Page<string>>();
    const load = vi.fn((key: string, cursor?: string) =>
      cursor === undefined
        ? Promise.resolve({ items: [`${key}1`], next_cursor: "2" })
        : late.promise,
    );
    const { result, rerender } = renderHook(({ key }) => usePages((c) => load(key, c), key), {
      initialProps: { key: "" },
    });
    await waitFor(() => {
      expect(result.current.items).toEqual(["1"]);
    });

    act(() => result.current.more?.());
    rerender({ key: "a" });
    await waitFor(() => {
      expect(result.current.items).toEqual(["a1"]);
    });
    rerender({ key: "" });
    await waitFor(() => {
      expect(result.current.items).toEqual(["1"]);
    });
    await act(async () => {
      late.resolve({ items: ["old 2"], next_cursor: null });
      await late.promise;
    });

    expect(result.current.items).toEqual(["1"]);
    expect(result.current.more).toBeDefined();
  });

  it("keeps the pages and retries the same page after a failure", async () => {
    let fail = true;
    const load = vi.fn((cursor?: string) => {
      if (cursor === undefined) return Promise.resolve({ items: ["1"], next_cursor: "2" });
      if (fail) return Promise.reject(new ApiError("serving_busy"));
      return Promise.resolve({ items: ["2"], next_cursor: null });
    });
    const { result } = renderHook(() => usePages(load, "k"));
    await waitFor(() => {
      expect(result.current.items).toEqual(["1"]);
    });

    act(() => result.current.more?.());
    await waitFor(() => {
      expect(result.current.code).toBe("serving_busy");
    });
    expect(result.current.items).toEqual(["1"]);
    fail = false;
    act(() => result.current.more?.());
    await waitFor(() => {
      expect(result.current.items).toEqual(["1", "2"]);
    });

    expect(load).toHaveBeenLastCalledWith("2");
    expect(result.current.more).toBeUndefined();
    expect(result.current.code).toBeUndefined();
  });

  it("fails when the first page fails", async () => {
    const { result } = renderHook(() =>
      usePages(() => Promise.reject(new ApiError("run_not_found")), "k"),
    );

    await waitFor(() => {
      expect(result.current.state).toBe("failed");
    });
    expect(result.current.code).toBe("run_not_found");
  });
});
