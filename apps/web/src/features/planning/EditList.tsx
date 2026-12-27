import type { Ref } from "react";
import { useIntl } from "react-intl";

import { Badge, Button, Card, focusRing } from "../../design-system";
import { Failure } from "../../lib/Failure";
import { MoreButton } from "../../lib/MoreButton";
import { moves, undone, type Edit } from "./edits";
import { useEditWords } from "./EditLines";
import { errorMessage, refusalMessage } from "./messages";
import type { Edits } from "./useEdits";
import type { Levels } from "./view";

export interface EditListProps {
  /** Takes the focus when the button that had it is gone. */
  ref: Ref<HTMLElement>;
  edits: Edits;
  levels: Levels;
  /** Takes an edit back. Without it, the list is only read. */
  onUndo?: (edit: Edit, button: HTMLElement) => void;
  /** Opens the comments on an edit. */
  onComments: (edit: Edit, button: HTMLElement) => void;
}

/** The edits of a plan, the newest first. */
export function EditList({
  ref,
  edits: { pages, look },
  levels,
  onUndo,
  onComments,
}: EditListProps) {
  const intl = useIntl();
  const words = useEditWords(levels);
  const gone = undone(pages.items);
  const going = undone(pages.items, true);
  return (
    <Card
      ref={ref}
      tabIndex={-1}
      className={focusRing}
      title={intl.formatMessage({ id: "planning.edits.title" })}
    >
      {pages.state === "loading" && (
        <p role="status">{intl.formatMessage({ id: "common.loading" })}</p>
      )}
      {pages.state === "failed" && (
        <Failure message={errorMessage} code={pages.code ?? "unexpected"} onRetry={look} />
      )}
      {pages.state === "ready" && pages.items.length === 0 && (
        <p className="text-sm text-fg-muted">{intl.formatMessage({ id: "planning.noEdits" })}</p>
      )}
      {pages.items.length > 0 && (
        <div className="overflow-x-auto">
          <table className="w-full text-sm">
            <thead className="text-left text-fg-muted">
              <tr>
                {(["seq", "when", "what", "reason", "state"] as const).map((name) => (
                  <th key={name} scope="col" className="py-2 pr-4 font-medium">
                    {intl.formatMessage({ id: `planning.edits.column.${name}` })}
                  </th>
                ))}
                <th scope="col">
                  <span className="sr-only">
                    {intl.formatMessage({ id: "planning.edits.column.actions" })}
                  </span>
                </th>
              </tr>
            </thead>
            <tbody>
              {pages.items.map((edit) => (
                <tr key={edit.id} className="border-t border-line-subtle align-top">
                  <th scope="row" className="py-2 pr-4 text-left font-normal">
                    {edit.seq}
                  </th>
                  <td className="py-2 pr-4">
                    {words.when(edit)}
                    <br />
                    {words.who(edit)}
                  </td>
                  <td className="min-w-52 py-2 pr-4">
                    <span className="font-medium">{words.what(edit)}</span>
                    <br />
                    {words.numbers(edit)}
                    <p className="text-fg-muted">{words.how(edit)}</p>
                  </td>
                  <td className="py-2 pr-4 break-words">{edit.reason}</td>
                  <td className="py-2 pr-4">
                    <State edit={edit} isUndone={gone.has(edit.seq)} added={words.added} />
                  </td>
                  <td className="py-2">
                    <div className="flex flex-wrap justify-end gap-2">
                      <Button
                        size="sm"
                        variant="secondary"
                        aria-label={intl.formatMessage(
                          { id: "planning.comment.ofEdit" },
                          { seq: edit.seq },
                        )}
                        onClick={(event) => {
                          onComments(edit, event.currentTarget);
                        }}
                      >
                        {intl.formatMessage({ id: "planning.comment.title" })}
                      </Button>
                      {onUndo !== undefined &&
                        moves(edit) &&
                        edit.status === "applied" &&
                        !gone.has(edit.seq) &&
                        !going.has(edit.seq) && (
                          <Button
                            size="sm"
                            variant="secondary"
                            aria-label={intl.formatMessage(
                              { id: "planning.undo.one" },
                              { seq: edit.seq },
                            )}
                            onClick={(event) => {
                              onUndo(edit, event.currentTarget);
                            }}
                          >
                            {intl.formatMessage({ id: "planning.undo" })}
                          </Button>
                        )}
                    </div>
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}
      <MoreButton message={errorMessage} pages={pages} />
    </Card>
  );
}

interface StateProps {
  edit: Edit;
  isUndone: boolean;
  added: (value: number) => string;
}

/** How an edit ended, in words. */
function State({ edit, isUndone, added }: StateProps) {
  const intl = useIntl();
  switch (edit.status) {
    case "pending":
      return <Badge tone="warning">{intl.formatMessage({ id: "planning.edits.pending" })}</Badge>;
    case "failed":
      return (
        <>
          <Badge tone="danger">{intl.formatMessage({ id: "planning.edits.failed" })}</Badge>
          <p>{intl.formatMessage({ id: refusalMessage(edit) })}</p>
        </>
      );
    case "applied":
      return (
        <>
          <Badge tone={isUndone ? "neutral" : "success"}>
            {intl.formatMessage({
              id: isUndone ? "planning.edits.undone" : "planning.edits.applied",
            })}
          </Badge>
          {moves(edit) && edit.delta !== null && (
            <p>
              {intl.formatMessage(
                { id: "planning.edits.added" },
                { delta: added(edit.delta), series: edit.series ?? 0 },
              )}
            </p>
          )}
        </>
      );
  }
}
