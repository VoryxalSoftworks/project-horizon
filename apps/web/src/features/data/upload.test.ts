import { beforeEach, describe, expect, it, vi } from "vitest";

import { FakeXhr, stubXhr } from "../../test/xhr";
import { ticket } from "./fixtures";
import { contentTypeOf, sendFile } from "./upload";

const file = new Blob(["a,b"]);

function start(change = {}) {
  const progress = vi.fn();
  const controller = new AbortController();
  const done = sendFile(ticket(change), file, progress, controller.signal);
  const [request] = FakeXhr.made;
  if (request === undefined) throw new Error("nothing was sent");
  return { progress, controller, done, request };
}

beforeEach(stubXhr);

describe("sendFile", () => {
  it("puts the file at the link with the ticket's headers, and neither its length nor a token", async () => {
    const { done, request } = start();
    request.answer(200);
    await done;

    expect([request.method, request.url]).toEqual(["PUT", ticket().url]);
    expect(request.sent).toBe(file);
    expect(request.headers).toEqual({ "Content-Type": "text/csv", "If-None-Match": "*" });
  });

  it("reports how much of the file is sent", async () => {
    const { done, request, progress } = start();
    request.progress(1, 4);
    request.progress(4, 4);
    request.answer(200);
    await done;

    expect(progress.mock.calls).toEqual([[0.25], [1]]);
  });

  it("says the link expired when the store refuses it after its time", async () => {
    const { done, request } = start({ expires_at: "2026-01-01T00:00:00Z" });
    request.answer(403);
    await expect(done).rejects.toMatchObject({ code: "link_expired" });
  });

  it.each([
    [
      "refused",
      (request: FakeXhr) => {
        request.answer(403);
      },
    ],
    ["cut", (request: FakeXhr) => request.onerror?.()],
  ])("says the file was not sent when it is %s before that", async (_, fail) => {
    const { done, request } = start();
    fail(request);
    await expect(done).rejects.toMatchObject({ code: "not_sent" });
  });

  it("stops when it is cancelled", async () => {
    const { done, request, controller } = start();
    controller.abort();
    await expect(done).rejects.toMatchObject({ code: "cancelled" });
    expect(request.aborted).toBe(true);
  });
});

describe("contentTypeOf", () => {
  it("goes by the extension, whatever its case", () => {
    expect(contentTypeOf("Vendas 2026.CSV")).toBe("text/csv");
    expect(contentTypeOf("a.b.xlsx")).toContain("spreadsheetml");
    expect(contentTypeOf("a.xls")).toBeUndefined();
    expect(contentTypeOf("csv")).toBeUndefined();
  });
});
