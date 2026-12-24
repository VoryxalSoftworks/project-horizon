import { render, screen } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";

import { FlagsProvider, useFlag } from "./flags";

function Feature({ flag }: { flag: string }) {
  return <p>{useFlag(flag) ? "on" : "off"}</p>;
}

function answer(body: unknown, status = 200) {
  return vi.fn(() =>
    Promise.resolve(
      new Response(JSON.stringify(body), {
        status,
        headers: { "Content-Type": "application/json" },
      }),
    ),
  );
}

afterEach(() => {
  vi.unstubAllGlobals();
});

describe("useFlag", () => {
  it("reads them again when what the reader may do changes", async () => {
    vi.stubGlobal("fetch", answer({ code: "forbidden" }, 403));
    const page = (readAs: string) => (
      <FlagsProvider readAs={readAs}>
        <Feature flag="planning.scenarios" />
      </FlagsProvider>
    );
    const { rerender } = render(page(""));
    expect(await screen.findByText("off")).toBeInTheDocument();
    vi.stubGlobal("fetch", answer({ flags: [{ key: "planning.scenarios", enabled: true }] }));
    rerender(page("data.read"));
    expect(await screen.findByText("on")).toBeInTheDocument();
  });

  it("reads the tenant's flags once, at boot", async () => {
    const fetch = answer({ flags: [{ key: "planning.scenarios", enabled: true }] });
    vi.stubGlobal("fetch", fetch);
    render(
      <FlagsProvider>
        <Feature flag="planning.scenarios" />
        <Feature flag="forecasting.review" />
      </FlagsProvider>,
    );
    expect(await screen.findByText("on")).toBeInTheDocument();
    expect(screen.getByText("off")).toBeInTheDocument(); // a flag the API does not know is off
    expect(fetch).toHaveBeenCalledTimes(1);
    expect((fetch.mock.calls[0] as unknown as [Request])[0].url).toMatch(
      /\/api\/v1\/feature-flags$/,
    );
  });

  it("keeps every flag off until the flags load, and when they can't be read", async () => {
    const fetch = answer({ code: "internal_error" }, 500);
    vi.stubGlobal("fetch", fetch);
    render(
      <FlagsProvider>
        <Feature flag="planning.scenarios" />
      </FlagsProvider>,
    );
    expect(screen.getByText("off")).toBeInTheDocument();
    await vi.waitFor(() => {
      expect(fetch).toHaveBeenCalled();
    });
    expect(screen.getByText("off")).toBeInTheDocument();
  });

  it("is off outside a provider", () => {
    render(<Feature flag="planning.scenarios" />);
    expect(screen.getByText("off")).toBeInTheDocument();
  });
});
