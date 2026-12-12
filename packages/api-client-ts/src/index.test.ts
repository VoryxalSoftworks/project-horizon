// @vitest-environment node
import { expect, test, vi } from "vitest";

import { createApiClient } from "./index";

test("calls the contract's path under the base URL", async () => {
  const fetch = vi.fn((request: Request) => Promise.resolve(Response.json({ url: request.url })));
  const api = createApiClient({ baseUrl: "http://api.test", fetch });

  await api.GET("/v1/batches/{batch_id}", { params: { path: { batch_id: "b1" } } });

  expect(fetch.mock.calls[0]?.[0].url).toBe("http://api.test/v1/batches/b1");
});
