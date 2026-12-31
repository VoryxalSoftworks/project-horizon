import { waitFor } from "@testing-library/react";
import { expect } from "vitest";

/**
 * Waits until the element that `find` returns has the focus, for a screen that moves it after the change is drawn (a
 * next frame, a dialog that closes). Everywhere else the focus comes with the change, and `toHaveFocus()` asks at once.
 */
export async function focused(find: () => HTMLElement | null): Promise<void> {
  await waitFor(() => {
    expect(find()).toHaveFocus();
  });
}
