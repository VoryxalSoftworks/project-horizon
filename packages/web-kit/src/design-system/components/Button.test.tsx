import { render, screen } from "@testing-library/react";
import { describe, expect, it } from "vitest";

import { Button } from "./Button";

describe("Button", () => {
  it("is a plain button by default, so it never submits a form by accident", () => {
    render(<Button>Salvar</Button>);
    expect(screen.getByRole("button", { name: "Salvar" })).toHaveAttribute("type", "button");
  });

  it("styles its child instead with asChild", () => {
    render(
      <Button asChild>
        <a href="#planos">Planos</a>
      </Button>,
    );
    const link = screen.getByRole("link", { name: "Planos" });
    expect(link).not.toHaveAttribute("type");
    expect(link.className).toContain("bg-accent");
  });
});
