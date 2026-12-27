/** The sign of a cell with comments, beside the padlock. The words are with it in the cell. */
export function CommentMark() {
  return (
    <svg
      aria-hidden="true"
      data-comments=""
      viewBox="0 0 14 14"
      width="13"
      height="13"
      className="absolute left-5 top-1/2 -translate-y-1/2 text-accent"
      fill="none"
      stroke="currentColor"
      strokeWidth="1.5"
      strokeLinejoin="round"
    >
      <path d="M2 2h10v7H6.5L4 11.5V9H2z" />
    </svg>
  );
}
