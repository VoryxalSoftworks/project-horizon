import { useIntl } from "react-intl";
import { useFormat } from "@horizon/web-kit/lib";

import { useAccount } from "../../auth/AuthProvider";
import type { Edit } from "./edits";
import { levelLabel } from "./messages";
import type { Levels } from "./view";

/** What the words are of: an edit, or the cells of a comment. */
type Cells = Pick<Edit, "scope" | "first" | "last" | "demand_type">;

const CODES = 3; // of a level that are named; the others are counted

/** An edit in words, for a table and for a sentence. The API has codes, without the names of what they are of, and no
 * names of people. */
export function useEditWords(levels: Levels) {
  const intl = useIntl();
  const { day, number } = useFormat();
  const { me } = useAccount();
  const quantity = (value: number) => number(value, { maximumFractionDigits: 2 });
  const words = {
    when: (edit: Edit) =>
      intl.formatDate(edit.created_at, { dateStyle: "short", timeStyle: "short" }),
    who: (edit: Edit) =>
      intl.formatMessage({
        id: edit.created_by === me.user_id ? "planning.edits.you" : "planning.edits.other",
      }),
    /** "Product: Family REF, SUC; Location: State SP". */
    where: (edit: Cells) =>
      edit.scope.length === 0
        ? intl.formatMessage({ id: "planning.edits.whole" })
        : edit.scope
            .map(({ codes, ...level }) =>
              intl.formatMessage(
                { id: "planning.edits.scope" },
                {
                  level: levelLabel(intl, level, levels),
                  codes: codes
                    .slice(0, CODES)
                    .map(
                      (code) =>
                        code ??
                        intl.formatMessage({
                          id: level.level === 1 ? "planning.unset" : "planning.outside",
                        }),
                    )
                    .join(", "),
                  more: Math.max(0, codes.length - CODES),
                },
              ),
            )
            .join("; "),
    periods: (edit: Cells) =>
      edit.first === edit.last
        ? day(edit.first)
        : intl.formatMessage(
            { id: "planning.edits.periods" },
            { first: day(edit.first), last: day(edit.last) },
          ),
    demand: (edit: Cells) =>
      edit.demand_type === null
        ? undefined
        : intl.formatMessage({ id: `data.value.${edit.demand_type}` }),
    what: (edit: Edit) =>
      intl.formatMessage(
        { id: `planning.edits.${edit.operation}` },
        {
          value:
            edit.operation === "delta"
              ? number(edit.value, { maximumFractionDigits: 2, signDisplay: "exceptZero" })
              : edit.operation === "scale"
                ? number(edit.value, { maximumFractionDigits: 6 })
                : quantity(edit.value),
          seq: edit.undoes ?? 0,
        },
      ),
    /** How it is shared between its series, or what it was shared by instead; undefined for an undo, a lock
     * and an unlock. */
    how: (edit: Edit) =>
      edit.rule === null
        ? undefined
        : intl.formatMessage(
            {
              id:
                edit.rule === "proportional" && edit.basis !== null && edit.basis !== "consensus"
                  ? `planning.how.instead.${edit.basis}`
                  : `planning.how.${edit.rule}`,
            },
            { count: edit.reference_periods ?? 0 },
          ),
    added: (value: number) =>
      number(value, { maximumFractionDigits: 2, signDisplay: "exceptZero" }),
  };
  return {
    ...words,
    /** The numbers that an edit, or a comment, is about. */
    numbers: (edit: Cells) =>
      [words.where(edit), words.periods(edit), words.demand(edit)]
        .filter((one) => one !== undefined)
        .join("; "),
  };
}

export interface EditLinesProps {
  title?: string;
  edits: Edit[];
  levels: Levels;
}

/** Some edits, one after the other: what a person has to know before they go on. */
export function EditLines({ title, edits, levels }: EditLinesProps) {
  const intl = useIntl();
  const words = useEditWords(levels);
  return (
    <div>
      {title !== undefined && <p className="font-medium">{title}</p>}
      <ul className="flex flex-col gap-1">
        {edits.map((edit) => (
          <li key={edit.id}>
            {intl.formatMessage(
              { id: "planning.edits.line" },
              {
                seq: edit.seq,
                when: words.when(edit),
                who: words.who(edit),
                what: words.what(edit),
                where: words.where(edit),
                periods: words.periods(edit),
                shared: edit.rule === null ? "no" : "yes",
                how: words.how(edit),
                reason: edit.reason,
              },
            )}
          </li>
        ))}
      </ul>
    </div>
  );
}
