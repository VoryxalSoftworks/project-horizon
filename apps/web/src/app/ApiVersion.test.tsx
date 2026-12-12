import { render, screen } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";

import { getVersion } from "../api/client";
import { ApiVersion } from "./ApiVersion";
import { withIntl } from "../test/intl";

vi.mock("../api/client", () => ({ getVersion: vi.fn() }));

describe("ApiVersion", () => {
  it("shows the version the API reports", async () => {
    vi.mocked(getVersion).mockResolvedValue("1.2.3");
    render(withIntl(<ApiVersion />));
    expect(await screen.findByText("Versão da API 1.2.3")).toBeInTheDocument();
  });

  it("shows nothing when the version can't be read", async () => {
    vi.mocked(getVersion).mockResolvedValue(undefined);
    const { container } = render(withIntl(<ApiVersion />));
    await vi.waitFor(() => {
      expect(getVersion).toHaveBeenCalled();
    });
    expect(container).toBeEmptyDOMElement();
  });
});
