/** Joins class names, skipping the falsy ones: `cx("a", flag && "b")`. */
export function cx(...classes: (string | false | null | undefined)[]): string {
  return classes.filter(Boolean).join(" ");
}

/** The focus ring every interactive component shows for keyboard focus (WCAG 2.4.7, 2.4.13). */
export const focusRing =
  "focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-focus";
