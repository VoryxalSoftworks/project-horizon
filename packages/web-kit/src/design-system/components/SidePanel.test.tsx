import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { useState } from "react";
import { describe, expect, it, vi } from "vitest";

import { focused } from "../../testing";
import { SidePanel } from "./SidePanel";

function Screen({ returned }: { returned: () => void }) {
  const [open, setOpen] = useState(true);
  return (
    <>
      <button type="button">Fora</button>
      {open && (
        <SidePanel
          title="Comentários"
          description="Bebidas"
          closeLabel="Fechar"
          onClose={() => {
            setOpen(false);
          }}
          onReturnFocus={returned}
        >
          <input aria-label="Texto" />
          <input
            aria-label="Lista"
            onKeyDown={(event) => {
              event.stopPropagation();
            }}
          />
        </SidePanel>
      )}
    </>
  );
}

describe("SidePanel", () => {
  it("takes the focus, and leaves the page beside it in use", async () => {
    render(<Screen returned={vi.fn()} />);
    const panel = screen.getByRole("dialog", { name: "Comentários" });
    expect(panel).toHaveAccessibleDescription("Bebidas");
    await focused(() => panel);
    const outside = screen.getByRole("button", { name: "Fora" }); // not hidden, as under a modal dialog
    fireEvent.pointerDown(outside);
    outside.focus();
    fireEvent.click(outside);
    expect(panel).toBeInTheDocument();
    fireEvent.keyDown(outside, { key: "Escape" });
    expect(panel).toBeInTheDocument();
  });

  it("closes with Esc from inside, unless what has the focus keeps it", async () => {
    const returned = vi.fn();
    render(<Screen returned={returned} />);
    fireEvent.keyDown(screen.getByLabelText("Lista"), { key: "Escape" });
    expect(screen.getByRole("dialog")).toBeInTheDocument();
    fireEvent.keyDown(screen.getByLabelText("Texto"), { key: "Escape" });
    expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
    await waitFor(() => {
      expect(returned).toHaveBeenCalledOnce();
    });
  });
});
