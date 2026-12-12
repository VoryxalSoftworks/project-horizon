import { fireEvent, render, screen } from "@testing-library/react";
import { describe, expect, it } from "vitest";

import { Button } from "./Button";
import { Tooltip } from "./Tooltip";

describe("Tooltip", () => {
  it("shows on keyboard focus and describes its trigger", async () => {
    render(
      <Tooltip content="Erro percentual absoluto médio">
        <Button variant="ghost">MAPE</Button>
      </Tooltip>,
    );
    const trigger = screen.getByRole("button", { name: "MAPE" });
    fireEvent.focus(trigger);

    expect(await screen.findByRole("tooltip")).toHaveTextContent("Erro percentual absoluto médio");
    expect(trigger).toHaveAccessibleDescription("Erro percentual absoluto médio");
  });
});
