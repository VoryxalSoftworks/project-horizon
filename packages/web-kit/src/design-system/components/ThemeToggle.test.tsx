import { fireEvent, render, screen } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";

import { ThemeToggle } from "./ThemeToggle";

const labels = { label: "Tema", light: "Claro", dark: "Escuro", system: "Sistema" };

describe("ThemeToggle", () => {
  it("presses the current choice and reports a new one", () => {
    const onValueChange = vi.fn();
    render(<ThemeToggle value="light" labels={labels} onValueChange={onValueChange} />);
    expect(screen.getByRole("button", { name: "Claro" })).toHaveAttribute("aria-pressed", "true");
    expect(screen.getByRole("button", { name: "Escuro" })).toHaveAttribute("aria-pressed", "false");

    fireEvent.click(screen.getByRole("button", { name: "Escuro" }));
    expect(onValueChange).toHaveBeenCalledWith("dark");
  });
});
