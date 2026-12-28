import { act, renderHook } from "@testing-library/react";
import { afterEach, beforeEach, expect, it, vi } from "vitest";

import { listEdits, type Edit } from "./edits";
import { useEdits } from "./useEdits";
import type { LivePlan } from "./useLivePlan";

vi.mock("./edits", async (load) => ({ ...(await load<object>()), listEdits: vi.fn() }));

let edits: Edit[];
const edit = (seq: number, status = "pending") => ({ id: String(seq), seq, status }) as Edit;
const now = (settled: number): LivePlan["now"] => ({
  seq: edits.length,
  settled,
  status: "draft",
  reviewed_at: null,
  pace: 45,
});
const seen = { seq: 0, pending: false };
const reads = () => vi.mocked(listEdits).mock.calls.length;
const pass = (ms: number) => act(() => vi.advanceTimersByTimeAsync(ms));

beforeEach(() => {
  vi.useFakeTimers();
  vi.spyOn(Math, "random").mockReturnValue(1);
  edits = [edit(1)];
  vi.mocked(listEdits).mockReset();
  vi.mocked(listEdits).mockImplementation(() =>
    Promise.resolve({ items: [...edits].reverse(), next_cursor: null }),
  );
});
afterEach(() => {
  vi.useRealTimers();
});

/** Somebody else's edit 1 waits, and then one that is made here. */
async function opened() {
  const { result, rerender } = renderHook(({ live }) => useEdits("p", seen, false, live), {
    initialProps: { live: now(0) },
  });
  await pass(0);
  edits.push(edit(2));
  act(() => {
    result.current.add(edit(2));
  });
  rerender({ live: now(0) });
  await pass(0);
  return { result, rerender };
}

it("reads an edit made here at once when it ends, also behind one of somebody else", async () => {
  const { result, rerender } = await opened();
  edits = [edit(1, "applied"), edit(2, "applied")];
  rerender({ live: now(2) });
  await pass(0);
  expect(result.current.settled).toBe(2);
});

it("keeps the pace for the edits of others while one made here waits", async () => {
  const { rerender } = await opened();
  const before = reads();
  for (let seq = 3; seq <= 12; seq += 1) {
    edits.push(edit(seq));
    rerender({ live: now(0) });
    await pass(400);
  }
  expect(reads()).toBe(before); // 4 s: neither the pace nor the look at one's own edit
  await pass(1000);
  expect(reads()).toBe(before + 1); // the look, in case the connection was lost
});
