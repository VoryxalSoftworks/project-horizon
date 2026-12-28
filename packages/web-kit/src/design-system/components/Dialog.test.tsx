import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { useRef, useState } from "react";
import { describe, expect, it, vi } from "vitest";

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

describe("a dialog that a screen opens", () => {
  it("gives the focus to what asks for it, and back where the screen says", async () => {
    const returned = vi.fn();
    function Screen() {
      const field = useRef<HTMLInputElement>(null);
      const [open, setOpen] = useState(true);
      return (
        <Dialog
          open={open}
          onOpenChange={setOpen}
          title="Motivo"
          closeLabel="Fechar"
          initialFocus={field}
          onReturnFocus={returned}
        >
          <input ref={field} aria-label="Texto" />
        </Dialog>
      );
    }
    render(<Screen />);
    await waitFor(() => {
      expect(screen.getByRole("textbox")).toHaveFocus();
    });
    fireEvent.click(screen.getByRole("button", { name: "Fechar" }));
    await waitFor(() => {
      expect(returned).toHaveBeenCalledOnce();
    });
  });
});
