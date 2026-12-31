import { render, screen } from "@testing-library/react";
import { type ReactElement, useEffect, useLayoutEffect, useRef, useState } from "react";
import { afterEach, describe, expect, it, vi } from "vitest";

import { focused } from "./focus";

/** Something said once an answer is there, as the screens do. */
function useAnswer(): string | undefined {
  const [text, setText] = useState<string>();
  useEffect(() => {
    const answer = setTimeout(() => {
      setText("done");
    }, 5);
    return () => {
      clearTimeout(answer);
    };
  }, []);
  return text;
}

function WithTheChange() {
  const text = useAnswer();
  const line = useRef<HTMLParagraphElement>(null);
  useLayoutEffect(() => {
    if (text !== undefined) line.current?.focus();
  }, [text]);
  return (
    <p ref={line} tabIndex={-1}>
      {text}
    </p>
  );
}

function AfterTheChange() {
  const text = useAnswer();
  const line = useRef<HTMLParagraphElement>(null);
  useEffect(() => {
    // eslint-disable-next-line no-restricted-syntax -- what the rule is for
    if (text !== undefined) line.current?.focus();
  }, [text]);
  return (
    <p ref={line} tabIndex={-1}>
      {text}
    </p>
  );
}

function Never() {
  return <p tabIndex={-1}>{useAnswer()}</p>;
}

/** Whether the line had the focus at the moment its text came. */
async function atOnce(screenOf: ReactElement): Promise<boolean | undefined> {
  vi.stubGlobal("IS_REACT_ACT_ENVIRONMENT", false); // effects run when they do in a browser
  let had: boolean | undefined;
  const watch = new MutationObserver(() => {
    if (had === undefined && document.body.textContent === "done")
      had = document.activeElement !== document.body;
  });
  watch.observe(document.body, { childList: true, subtree: true, characterData: true });
  render(screenOf);
  await focused(() => screen.getByText("done"));
  watch.disconnect();
  return had;
}

afterEach(() => {
  vi.unstubAllGlobals();
});

describe("the focus", () => {
  it("comes with the text in a layout effect", async () => {
    expect(await atOnce(<WithTheChange />)).toBe(true);
  });

  it("comes after it in an effect, which is why the rule refuses that", async () => {
    expect(await atOnce(<AfterTheChange />)).toBe(false);
  });

  it("is missed when the screen never moves it", async () => {
    render(<Never />);
    await screen.findByText("done");
    await expect(focused(() => screen.getByText("done"))).rejects.toThrow(/focus/);
  });
});
