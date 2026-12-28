import { render, screen } from "@testing-library/react";
import { describe, expect, it } from "vitest";

import { TextField } from "./TextField";

describe("TextField", () => {
  it("labels the input and announces the hint", () => {
    render(<TextField label="Nome" hint="Até 60 caracteres." />);
    const input = screen.getByRole("textbox", { name: "Nome" });
    expect(input).toHaveAccessibleDescription("Até 60 caracteres.");
    expect(input).not.toBeInvalid();
  });

  it("marks an error as invalid and announces it", () => {
    render(<TextField label="Nome" hint="Até 60 caracteres." error="Informe um nome." />);
    const input = screen.getByRole("textbox", { name: "Nome" });
    expect(input).toBeInvalid();
    expect(input).toHaveAccessibleDescription("Até 60 caracteres. Informe um nome.");
  });
});
