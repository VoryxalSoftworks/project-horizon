import type { CellLock, Mark } from "./locks";

/** The sign of a cell's locks: a filled padlock when all of it is locked, one in outline when a part is, and a sign
 * for what is not known yet. The words are beside it. */
export function LockMark({ lock: { mark, known } }: { lock: CellLock }) {
  const place = "absolute left-1 top-1/2 -translate-y-1/2 text-fg-muted";
  if (mark !== undefined) return <Padlock mark={mark} className={place} />;
  if (known === "known") return null;
  return (
    <span aria-hidden="true" className={`${place} text-xs`}>
      {known === "failed" ? "?" : "…"}
    </span>
  );
}

function Padlock({ mark, className }: { mark: Mark; className: string }) {
  return (
    <svg
      aria-hidden="true"
      data-lock={mark.whole ? "whole" : "part"}
      viewBox="0 0 12 14"
      width="12"
      height="14"
      className={className}
      fill="none"
      stroke="currentColor"
      strokeWidth="1.5"
    >
      <path d="M3.25 6V4a2.75 2.75 0 0 1 5.5 0v2" />
      <rect
        x="1.25"
        y="6"
        width="9.5"
        height="7"
        rx="1"
        fill={mark.whole ? "currentColor" : "none"}
      />
    </svg>
  );
}
