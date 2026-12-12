import { render, screen } from "@testing-library/react";
import { describe, expect, it } from "vitest";

import { App } from "./App";
import { messages } from "./messages";

describe("App", () => {
  it("renders the home page inside the shell", async () => {
    render(<App />);
    expect(
      await screen.findByRole("heading", { level: 1, name: messages.home.title }),
    ).toBeInTheDocument();
    expect(screen.getByRole("main")).toBeInTheDocument();
    expect(screen.getByRole("link", { name: messages.home.navLabel })).toHaveAttribute(
      "aria-current",
      "page",
    );
  });
});
