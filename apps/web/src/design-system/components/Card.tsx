import { useId, type ComponentProps, type ReactNode } from "react";

import { cx } from "../cx";

export interface CardProps extends Omit<ComponentProps<"section">, "title"> {
  /** Names the card; it becomes a labelled region. */
  title?: string;
  headingLevel?: 2 | 3 | 4;
  /** Buttons or links shown next to the title. */
  actions?: ReactNode;
}

export function Card({
  title,
  headingLevel = 2,
  actions,
  className,
  children,
  ...props
}: CardProps) {
  const headingId = useId();
  const Heading = `h${String(headingLevel)}` as "h2" | "h3" | "h4";
  return (
    <section
      aria-labelledby={title === undefined ? undefined : headingId}
      className={cx("rounded-card border border-line-subtle bg-surface-raised p-5", className)}
      {...props}
    >
      {(title !== undefined || actions !== undefined) && (
        <header className="mb-3 flex items-center justify-between gap-3">
          {title !== undefined && (
            <Heading id={headingId} className="text-base font-semibold text-fg">
              {title}
            </Heading>
          )}
          {actions}
        </header>
      )}
      <div className="text-sm text-fg">{children}</div>
    </section>
  );
}
