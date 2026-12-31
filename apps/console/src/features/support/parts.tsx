/** What the sections of the page of an open access are made of: a list of rows, their details, and how a value reads. */
import { useEffect, useState, type ReactNode } from "react";
import { useIntl } from "react-intl";
import { Button, Card } from "@horizon/web-kit/design-system";
import { Failure, MoreButton, useLoad, type Pages } from "@horizon/web-kit/lib";

import { known } from "../../i18n/locales";
import { supportError, type AccessKey } from "./api";

export interface SectionProps {
  access: AccessKey;
  /** The version of the list that was approved. */
  covers: number;
  /** The service refused a look, with this code: the access may be over. */
  onRefused: (code: string) => void;
}

/** The first version of the list with the numbers of forecasts and plans. */
export const NUMBERS_SINCE = 3;

export function useRefusal(code: string | undefined, onRefused: (code: string) => void) {
  useEffect(() => {
    if (code === "support_access_wrong_state" || code === "tenant_not_active") onRefused(code);
    // eslint-disable-next-line react-hooks/exhaustive-deps -- once for each refusal
  }, [code]);
}

export type Column =
  | "run"
  | "load"
  | "scope"
  | "file"
  | "status"
  | "asOf"
  | "dataset"
  | "rows"
  | "created"
  | "finished"
  | "name"
  | "version"
  | "submitted"
  | "review"
  | "published"
  | "when"
  | "next"
  | "changed"
  | "closed"
  | "seen"
  | "certificate"
  | "agent"
  | "ran"
  | "webhook"
  | "host"
  | "events"
  | "failing"
  | "disabled"
  | "delivery"
  | "event"
  | "attempts"
  | "answer"
  | "plan"
  | "mapping"
  | "more";

interface ListedProps {
  title: string;
  columns: readonly Column[];
  pages: Pages<unknown>;
  onRetry: () => void;
  children: ReactNode;
}

export function Listed({ title, columns, pages, onRetry, children }: ListedProps) {
  const intl = useIntl();
  return (
    <Card title={title}>
      {pages.state === "loading" && (
        <p role="status">{intl.formatMessage({ id: "common.loading" })}</p>
      )}
      {pages.state === "failed" && (
        <Failure code={pages.code ?? "unexpected"} message={supportError} onRetry={onRetry} />
      )}
      {pages.state === "ready" && pages.items.length === 0 && (
        <p>{intl.formatMessage({ id: "support.empty" })}</p>
      )}
      {pages.items.length > 0 && (
        <>
          <div className="overflow-x-auto">
            <table className="w-full text-sm">
              <thead className="text-left text-fg-muted">
                <tr>
                  {columns.map((name) => (
                    <th key={name} scope="col" className="py-2 pr-3">
                      {intl.formatMessage({ id: `support.column.${name}` })}
                    </th>
                  ))}
                </tr>
              </thead>
              <tbody>{children}</tbody>
            </table>
          </div>
          <MoreButton pages={pages} message={supportError} />
        </>
      )}
    </Card>
  );
}

interface RowProps {
  id: string;
  cells: readonly ReactNode[];
  /** What the button shows; a list without details has none. Without `onToggle` this row has nothing to show. */
  more?: "support.settings" | "support.quality" | "support.versions" | "support.numbers";
  isOpen?: boolean;
  onToggle?: () => void;
  /** Another button, for something of the row that is read apart. The children are of the one that is open. */
  second?: { more: "support.numbers"; isOpen: boolean; onToggle: () => void };
  children?: ReactNode;
}

export function Row(props: RowProps) {
  const { id, cells, more, isOpen = false, onToggle, second, children } = props;
  const intl = useIntl();
  return (
    <>
      <tr className="border-t border-line-subtle align-top">
        <th scope="row" className="py-2 pr-3 text-left font-mono text-xs font-normal">
          {id}
        </th>
        {cells.map((cell, place) => (
          <td key={place} className="min-w-28 py-2 pr-3 wrap-anywhere">
            {cell}
          </td>
        ))}
        {more !== undefined && (
          <td className="py-2">
            <div className="flex gap-2">
              {onToggle !== undefined && (
                <Button size="sm" variant="secondary" aria-expanded={isOpen} onClick={onToggle}>
                  {intl.formatMessage({ id: more })}
                </Button>
              )}
              {second !== undefined && (
                <Button
                  size="sm"
                  variant="secondary"
                  aria-expanded={second.isOpen}
                  onClick={second.onToggle}
                >
                  {intl.formatMessage({ id: second.more })}
                </Button>
              )}
            </div>
          </td>
        )}
      </tr>
      {(isOpen || second?.isOpen === true) && (
        <tr>
          <td colSpan={cells.length + 2} className="py-3">
            {children}
          </td>
        </tr>
      )}
    </>
  );
}

interface DetailProps<T> {
  id: string;
  load: () => Promise<T>;
  onRefused: (code: string) => void;
  children: (found: T) => ReactNode;
}

/** One item, read when it is opened. */
export function Detail<T>({ id, load, onRefused, children }: DetailProps<T>) {
  const intl = useIntl();
  const [round, setRound] = useState(0);
  const found = useLoad(load, `${id} ${String(round)}`);
  useRefusal(found.kind === "failed" ? found.code : undefined, onRefused);
  if (found.kind === "loading")
    return <p role="status">{intl.formatMessage({ id: "common.loading" })}</p>;
  if (found.kind === "failed")
    return (
      <Failure
        code={found.code}
        message={supportError}
        onRetry={() => {
          setRound((before) => before + 1);
        }}
      />
    );
  return children(found.value);
}

export function Fact({
  name,
  children,
}: {
  name:
    | "support.snapshot"
    | "support.inventory"
    | "support.version"
    | "support.settings"
    | "support.problems"
    | "support.rows"
    | "support.grain"
    | "support.findings"
    | "support.totals"
    | "support.tenant.integrity"
    | "support.tenant.classes"
    | "support.tenant.variation"
    | "support.tenant.levels"
    | "support.tenant.leadTime"
    | "support.tenant.review";
  children: ReactNode;
}) {
  const intl = useIntl();
  return (
    <div>
      <dt className="text-fg-muted">{intl.formatMessage({ id: name })}</dt>
      <dd className="wrap-anywhere">{children}</dd>
    </div>
  );
}

/** What the platform's own code wrote, as it is: whoever reads it knows its names. */
export function Json({ value }: { value: unknown }) {
  if (value === null) return "—";
  return (
    <pre className="overflow-x-auto text-xs whitespace-pre-wrap">
      {JSON.stringify(value, null, 2)}
    </pre>
  );
}

export function Time({ at }: { at: string | null }) {
  const intl = useIntl();
  return at === null ? "—" : intl.formatDate(at, { dateStyle: "short", timeStyle: "medium" });
}

/** A state in words, with the code of why, which the runbooks and the logs use. */
export function Named({
  prefix,
  name,
  why,
}: {
  prefix: "support.status";
  name: string;
  why: string | null;
}) {
  const intl = useIntl();
  const id = known(prefix, name);
  const words = id === undefined ? name : intl.formatMessage({ id });
  return why === null ? words : `${words} (${why})`;
}
