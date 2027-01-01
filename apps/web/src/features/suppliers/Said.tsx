import { useLayoutEffect, useRef } from "react";

/** What came of the last thing done. It takes the focus, since the button or the form that had it may be gone.
 * `turn` changes when the same words are said again. */
export function Said({ text, turn = 0 }: { text: string | undefined; turn?: number }) {
  const words = useRef<HTMLParagraphElement>(null);
  useLayoutEffect(() => {
    if (text !== undefined) words.current?.focus();
  }, [text, turn]);
  // Always there, so that a screen reader is told when it gets words.
  return (
    <p ref={words} role="status" tabIndex={-1} className="focus:outline-none">
      {text}
    </p>
  );
}
