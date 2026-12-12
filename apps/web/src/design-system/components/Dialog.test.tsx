import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { describe, expect, it } from "vitest";

import { Button } from "./Button";
import { Dialog } from "./Dialog";

describe("Dialog", () => {
  it("opens from its trigger and returns focus when closed", async () => {
    render(
      <Dialog
        trigger={<Button>Publicar</Button>}
        title="Publicar?"
        description="Fica visível."
        closeLabel="Fechar"
      />,
    );
    const trigger = screen.getByRole("button", { name: "Publicar" });
    trigger.focus();
    fireEvent.click(trigger);

    const dialog = await screen.findByRole("dialog", { name: "Publicar?" });
    expect(dialog).toHaveAccessibleDescription("Fica visível.");

    fireEvent.click(screen.getByRole("button", { name: "Fechar" }));
    expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
    await waitFor(() => {
      expect(trigger).toHaveFocus();
    });
  });
});
