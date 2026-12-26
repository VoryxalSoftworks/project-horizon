import { defaultRangeExtractor, useVirtualizer, type Range } from "@tanstack/react-virtual";
import {
  useId,
  useImperativeHandle,
  useLayoutEffect,
  useRef,
  useState,
  type KeyboardEvent,
  type MouseEvent,
  type Ref,
} from "react";
import { useIntl } from "react-intl";

import { cx, focusRing } from "../../design-system";
import { useFormat } from "../../lib/format";
import { readNumber } from "./edits";
import { errorMessage } from "./messages";
import type { Line } from "./useGrid";
import type { Ranges } from "./useRanges";
import { pathKey, type Bucket, type Level, type Path } from "./view";

const NAME_WIDTH = 260;
/** The cells, and those with a second line under the number. */
const ONE_LINE = { height: 36, width: 112 };
const TWO_LINES = { height: 52, width: 208 };
/** The columns before the periods: the row's name, and how many series it adds up. */
const NAME = 0;
const SERIES = 1;
const BEFORE_PERIODS = 2;
const PAGE_ROWS = 10;
const INDENT = 16;
/** Deeper rows are no further in, or their names would not fit; `aria-level` has the depth. */
const MAX_INDENTS = 7;

/** What a cell shows: its number and, with ranges, the line under it. */
interface Content {
  value: string;
  note?: string;
  /** Both, for who cannot see them. */
  spoken?: string;
}

/** A new total that a person typed in a cell. */
export interface Typed {
  path: Path;
  /** The first day of the column's period. */
  start: string;
  value: number;
  /** What the cell showed. */
  shown: number;
  /** The cell in words: its row, inside the rows above it, and its period. */
  row: string;
  period: string;
}

export interface GridTableProps {
  ref?: Ref<HTMLDivElement>;
  label: string;
  lines: Line[];
  periods: string[];
  bucket: Bucket | undefined;
  /** The levels of the rows, from the outside in. */
  levels: Level[];
  /** The second line of the cells; without them, the cells have one. */
  ranges: Ranges | undefined;
  onToggle: (path: Path) => void;
  /** The next page inside a row, or again what failed. */
  onRead: (path: Path) => void;
  /** Takes the new total of a cell. Without it, nothing can be typed. */
  onType?: (typed: Typed) => void;
}

/** The rows of a view as a tree with the periods beside them. Only what is on screen is in the page, so thousands of
 * rows stay fast. The table takes the focus as a whole, and the arrows move the cell that is read: a cell that
 * scrolls away never loses the keyboard's place. */
export function GridTable({
  ref,
  label,
  lines,
  periods,
  bucket,
  levels,
  ranges,
  onToggle,
  onRead,
  onType,
}: GridTableProps) {
  const intl = useIntl();
  const { number, day, month } = useFormat();
  const id = useId();
  const scroller = useRef<HTMLDivElement>(null);
  useImperativeHandle(ref, () => scroller.current as HTMLDivElement);
  const [active, setActive] = useState({ key: lines[0]?.key, row: 0, column: NAME });
  // By its key while the line is there; a line that left, such as "load more", gives its place to the next one.
  const found = lines.findIndex((line) => line.key === active.key);
  const activeRow = found >= 0 ? found : Math.min(active.row, lines.length - 1);
  if (found >= 0 && found !== active.row) setActive({ ...active, row: found }); // rows opened or closed above it
  const columns = BEFORE_PERIODS + periods.length;
  const activeColumn = Math.min(active.column, columns - 1);
  const size = ranges === undefined ? ONE_LINE : TWO_LINES;

  // The active cell stays in the page when it scrolls away: `aria-activedescendant` names it.
  const withActive = (place: number) => (range: Range) => {
    const shown = defaultRangeExtractor(range);
    return shown.includes(place) || place < 0 || place >= range.count
      ? shown
      : [...shown, place].sort((one, other) => one - other);
  };
  // eslint-disable-next-line react-hooks/incompatible-library -- a memoized copy would be stale; nothing here is memoized
  const rowsShown = useVirtualizer({
    count: lines.length,
    getScrollElement: () => scroller.current,
    estimateSize: () => size.height,
    getItemKey: (place) => lines[place]?.key ?? place,
    overscan: 8,
    paddingStart: size.height,
    scrollPaddingStart: size.height,
    rangeExtractor: withActive(activeRow),
  });
  const columnsShown = useVirtualizer({
    horizontal: true,
    count: columns - 1, // all but the name, which never scrolls away
    getScrollElement: () => scroller.current,
    estimateSize: () => size.width,
    overscan: 2,
    paddingStart: NAME_WIDTH,
    scrollPaddingStart: NAME_WIDTH,
    rangeExtractor: withActive(activeColumn - 1),
  });
  // Cells of another size: the same rows and periods stay in sight.
  const sized = useRef(size);
  useLayoutEffect(() => {
    const before = sized.current;
    sized.current = size;
    if (before === size) return;
    columnsShown.measure();
    const box = scroller.current;
    if (box === null) return;
    // From where the table was: the browser has already cut the box's own to a smaller table's end.
    box.scrollTop = ((rowsShown.scrollOffset ?? 0) * size.height) / before.height;
    box.scrollLeft = ((columnsShown.scrollOffset ?? 0) * size.width) / before.width;
  }, [size, rowsShown, columnsShown]);
  // Not from `columnsShown`, which has the new size only after the effect: the scroll would stop at the old end.
  const width = NAME_WIDTH + (columns - 1) * size.width;
  const visible = columnsShown.getVirtualItems();

  const [typing, setTyping] = useState<Typing>();
  // Gone when editing ends, such as when the plan is submitted, and with the cell.
  const field =
    onType !== undefined && typing?.row === lines[activeRow]?.key && typing?.column === activeColumn
      ? typing
      : undefined;
  const startTyping = (line: Line | undefined, column: number, text?: string) => {
    if (onType === undefined || line?.kind !== "row") return;
    const value = line.row.consensus[column - BEFORE_PERIODS];
    if (value === undefined) return;
    const before = number(value, { useGrouping: false, maximumFractionDigits: 6 });
    setTyping({ row: line.key, column, before, text: text ?? before, wrong: false });
  };
  const stopTyping = () => {
    setTyping(undefined);
    scroller.current?.focus({ preventScroll: true });
  };
  const send = ({ before, text, column }: Typing) => {
    const line = lines[activeRow];
    const start = periods[column - BEFORE_PERIODS];
    if (text === before || line?.kind !== "row" || start === undefined) {
      stopTyping();
      return;
    }
    const value = readNumber(text, intl.formatNumberToParts(12345.6));
    if (value === undefined) {
      setTyping((now) => now && { ...now, wrong: true });
      return;
    }
    stopTyping();
    const inside = line.path.flatMap((_, place) => {
      const key = pathKey(line.path.slice(0, place + 1));
      const above = lines.find((one) => one.key === key);
      return above?.kind === "row" ? [nameOf(above)] : [];
    });
    onType?.({
      path: line.path,
      start,
      value,
      shown: line.row.consensus[column - BEFORE_PERIODS] ?? 0,
      row: inside.join(" › "),
      period: period(start),
    });
  };

  const goTo = (row: number, column: number) => {
    const at = Math.max(0, Math.min(row, lines.length - 1));
    const to = Math.max(0, Math.min(column, columns - 1));
    setActive({ key: lines[at]?.key, row: at, column: to });
    rowsShown.scrollToIndex(at);
    if (to > NAME) columnsShown.scrollToIndex(to - 1);
  };

  const act = (line: Line) => {
    if (line.kind === "row" && line.canOpen) onToggle(line.path);
    if (line.kind === "more" || line.kind === "failed") onRead(line.path);
  };

  const onKeyDown = (event: KeyboardEvent) => {
    const line = lines[activeRow];
    if (line === undefined || event.altKey || event.metaKey) return;
    if (event.target !== event.currentTarget) return; // of the field in a cell
    const canType = onType !== undefined && line.kind === "row" && activeColumn >= BEFORE_PERIODS;
    if (
      canType &&
      (["Enter", "F2"].includes(event.key) || (/^\d$/.test(event.key) && !event.ctrlKey))
    ) {
      event.preventDefault();
      startTyping(line, activeColumn, event.key.length === 1 ? event.key : undefined);
      return;
    }
    const atName = activeColumn === NAME;
    const moves: Record<string, () => void> = {
      ArrowDown: () => {
        goTo(activeRow + 1, activeColumn);
      },
      ArrowUp: () => {
        goTo(activeRow - 1, activeColumn);
      },
      PageDown: () => {
        goTo(activeRow + PAGE_ROWS, activeColumn);
      },
      PageUp: () => {
        goTo(activeRow - PAGE_ROWS, activeColumn);
      },
      Home: () => {
        goTo(event.ctrlKey ? 0 : activeRow, NAME);
      },
      End: () => {
        goTo(event.ctrlKey ? lines.length - 1 : activeRow, columns - 1);
      },
      ArrowRight: () => {
        if (atName && line.kind === "row" && line.canOpen && !line.isOpen) onToggle(line.path);
        else goTo(activeRow, activeColumn + 1);
      },
      ArrowLeft: () => {
        if (!atName) goTo(activeRow, activeColumn - 1);
        else if (line.kind === "row" && line.isOpen) onToggle(line.path);
        else {
          const parent = JSON.stringify(line.kind === "row" ? line.path.slice(0, -1) : line.path);
          const place = lines.findIndex((one) => one.key === parent);
          if (place >= 0) goTo(place, NAME);
        }
      },
      Enter: () => {
        act(line);
      },
      " ": () => {
        act(line);
      },
    };
    const move = moves[event.key];
    if (move === undefined) return;
    event.preventDefault(); // the browser would scroll as well
    move();
  };

  // The forecast's own periods are months when each one starts on the first day of a month.
  const monthly =
    bucket === "month" ||
    (bucket === undefined && periods.length > 1 && periods.every((start) => start.endsWith("-01")));
  const placeOf = (event: MouseEvent) => {
    if (event.target instanceof HTMLInputElement) return undefined;
    const cell = (event.target as Element).closest("[aria-colindex]");
    const row = Number(cell?.closest("[aria-rowindex]")?.getAttribute("aria-rowindex"));
    // Not the header, whose index is 1.
    return cell && row > 1
      ? { row: row - 2, column: Number(cell.getAttribute("aria-colindex")) - 1 }
      : undefined;
  };
  const onClick = (event: MouseEvent) => {
    const place = placeOf(event);
    if (place) goTo(place.row, place.column);
  };
  const onDoubleClick = (event: MouseEvent) => {
    const place = placeOf(event);
    if (place) startTyping(lines[place.row], place.column);
  };

  const period = (start: string) => {
    if (bucket === "quarter")
      return intl.formatMessage(
        { id: "planning.quarter" },
        { quarter: Math.ceil(Number(start.slice(5, 7)) / 3), year: start.slice(0, 4) },
      );
    return monthly ? month(start) : day(start);
  };
  // Whole numbers when they are large, and never a zero for a small quantity.
  const quantity = (value: number) =>
    number(
      value,
      Math.abs(value) >= 100 ? { maximumFractionDigits: 0 } : { maximumSignificantDigits: 3 },
    );
  const contentOf = (line: Line & { kind: "row" }, column: number): Content => {
    const { row } = line;
    const range = ranges?.rows.get(line.key);
    if (column === SERIES) {
      const value = number(row.series);
      // One series has a range of its own, measured or not.
      if (range === undefined || row.series === 1 || range.measured_series >= row.series)
        return { value };
      const measured = number(range.measured_series);
      return {
        value,
        note: intl.formatMessage({ id: "planning.ranges.measured" }, { measured, series: value }),
      };
    }
    const place = column - BEFORE_PERIODS;
    const found = row.consensus[place];
    const value = found === undefined ? "–" : quantity(found);
    if (ranges === undefined) return { value };
    if (range === undefined)
      return { value, note: ranges.code === undefined ? "…" : "", spoken: value };
    const [low, high] = [range.low?.[place], range.high?.[place]];
    if (low === undefined || high === undefined)
      return {
        value,
        note: intl.formatMessage({ id: "planning.ranges.none" }),
        spoken: intl.formatMessage({ id: "planning.ranges.spokenNone" }, { value }),
      };
    const between = { value, low: quantity(low), high: quantity(high) };
    const forecast = quantity(row.values[place] ?? 0);
    // The range is the forecast's: under a number that an edit changed, it says so.
    if (forecast !== value)
      return {
        value,
        note: intl.formatMessage({ id: "planning.ranges.forecast" }, between),
        spoken: intl.formatMessage(
          { id: "planning.ranges.spokenEdited" },
          { ...between, forecast },
        ),
      };
    return {
      value,
      note: `${between.low} – ${between.high}`,
      spoken: intl.formatMessage({ id: "planning.ranges.spoken" }, between),
    };
  };
  const nameOf = (line: Line & { kind: "row" }) =>
    line.row.code === null
      ? // A member always has a code: a series without one just names none, such as no customer.
        intl.formatMessage({
          id: levels[line.path.length - 1]?.level === 1 ? "planning.unset" : "planning.outside",
        })
      : (line.row.name ?? line.row.code);

  const cellId = (row: number, column: number) => `${id}-${String(row)}-${String(column)}`;
  const cell = (row: number, column: number, className?: string) => ({
    id: cellId(row, column),
    "aria-colindex": column + 1,
    className: cx(
      "absolute top-0 flex h-full px-3",
      row === activeRow &&
        column === activeColumn &&
        "group-focus-visible:outline-2 group-focus-visible:-outline-offset-2 group-focus-visible:outline-accent",
      className,
    ),
  });
  const atColumn = (start: number) => ({ left: start, width: size.width });
  const nameCell = "sticky left-0 z-10 border-r border-line bg-surface";

  const wrongId = `${id}-wrong`;

  return (
    <>
      {field?.wrong === true && (
        <p id={wrongId} role="alert" className="text-sm font-medium text-danger">
          {intl.formatMessage({ id: "planning.edit.notNumber" }, { example: number(1234.5) })}
        </p>
      )}
      <div
        ref={scroller}
        role="treegrid"
        aria-readonly={onType === undefined}
        tabIndex={0}
        aria-label={label}
        aria-rowcount={lines.length + 1}
        aria-colcount={columns}
        aria-activedescendant={lines.length > 0 ? cellId(activeRow, activeColumn) : undefined}
        className={cx(
          "group isolate max-h-[70vh] overflow-auto rounded-card border border-line bg-surface text-sm",
          focusRing,
        )}
        onKeyDown={onKeyDown}
        onClick={onClick}
        onDoubleClick={onDoubleClick}
      >
        <div
          role="rowgroup"
          className="relative"
          style={{ height: rowsShown.getTotalSize(), width, minWidth: "100%" }}
        >
          <div
            role="row"
            aria-rowindex={1}
            className="sticky top-0 z-20 border-b border-line bg-surface font-medium text-fg-muted"
            style={{ height: size.height }}
          >
            <div
              role="columnheader"
              aria-colindex={1}
              className={cx("flex h-full items-center px-3", nameCell)}
              style={{ width: NAME_WIDTH }}
            >
              {intl.formatMessage({ id: "planning.column.name" })}
            </div>
            {visible.map(({ index, start }) => (
              <div
                key={index}
                role="columnheader"
                aria-colindex={index + 2}
                className="absolute top-0 flex h-full flex-col items-end justify-center px-3"
                style={atColumn(start)}
              >
                {index + 1 === SERIES
                  ? intl.formatMessage({ id: "planning.column.series" })
                  : period(periods[index + 1 - BEFORE_PERIODS] ?? "")}
                {ranges !== undefined && index + 1 - BEFORE_PERIODS >= ranges.measured && (
                  <span className="text-xs font-normal">
                    {intl.formatMessage({ id: "planning.ranges.untestedColumn" })}
                  </span>
                )}
              </div>
            ))}
          </div>
          {rowsShown.getVirtualItems().map(({ index, start, key }) => {
            const line = lines[index];
            if (line === undefined) return null;
            const depth = line.kind === "row" ? line.path.length : line.path.length + 1;
            const indent = { paddingLeft: 12 + Math.min(depth - 1, MAX_INDENTS) * INDENT };
            const row = {
              role: "row",
              "aria-rowindex": index + 2,
              "aria-level": depth,
              className: "absolute left-0 border-b border-line-subtle",
              style: { top: start, height: size.height, width: "100%" },
            };
            const press = () => {
              scroller.current?.focus({ preventScroll: true });
              act(line);
            };
            if (line.kind !== "row")
              return (
                <div key={key} {...row}>
                  <div
                    role="gridcell"
                    aria-colspan={columns}
                    {...cell(
                      index,
                      activeColumn,
                      "sticky left-0 w-max items-center gap-3 text-fg-muted",
                    )}
                    aria-colindex={1}
                    style={indent}
                  >
                    {line.kind === "loading" && intl.formatMessage({ id: "common.loading" })}
                    {line.kind === "failed" &&
                      intl.formatMessage({ id: errorMessage(line.code ?? "unexpected") })}
                    {line.kind !== "loading" && (
                      <button
                        type="button"
                        tabIndex={-1}
                        className="text-accent underline"
                        onClick={press}
                      >
                        {intl.formatMessage({
                          id: line.kind === "failed" ? "common.retry" : "common.more",
                        })}
                      </button>
                    )}
                  </div>
                </div>
              );
            const name = nameOf(line);
            return (
              <div key={key} {...row} aria-expanded={line.canOpen ? line.isOpen : undefined}>
                <div
                  role="rowheader"
                  {...cell(index, NAME, cx(nameCell, "items-center gap-2"))}
                  style={{ ...indent, width: NAME_WIDTH }}
                >
                  {line.canOpen ? (
                    <button
                      type="button"
                      tabIndex={-1}
                      aria-label={intl.formatMessage(
                        { id: line.isOpen ? "planning.close" : "planning.open" },
                        { name },
                      )}
                      className="flex size-5 shrink-0 items-center justify-center rounded-control hover:bg-surface-raised"
                      onClick={press}
                    >
                      <span aria-hidden="true">{line.isOpen ? "▾" : "▸"}</span>
                    </button>
                  ) : (
                    <span className="size-5 shrink-0" />
                  )}
                  <span className="truncate" title={name}>
                    {name}
                  </span>
                  {line.row.name !== null && (
                    <span className="truncate text-xs text-fg-muted">{line.row.code}</span>
                  )}
                </div>
                {visible.map(({ index: place, start: left }) => {
                  const { value, note, spoken } = contentOf(line, place + 1);
                  const typed =
                    index === activeRow && place + 1 === activeColumn ? field : undefined;
                  const hidden = spoken !== undefined || typed !== undefined || undefined;
                  const noteId = `${cellId(index, place + 1)}-note`;
                  return (
                    <div
                      key={place}
                      role="gridcell"
                      {...cell(index, place + 1, "flex-col items-end justify-center tabular-nums")}
                      style={atColumn(left)}
                    >
                      {typed !== undefined && (
                        <CellField
                          label={intl.formatMessage(
                            { id: "planning.edit.field" },
                            {
                              row: name,
                              period: period(periods[place + 1 - BEFORE_PERIODS] ?? ""),
                            },
                          )}
                          typing={typed}
                          wrongId={wrongId}
                          noteId={ranges === undefined ? undefined : noteId}
                          onText={(text) => {
                            setTyping({ ...typed, text, wrong: false });
                          }}
                          onSend={() => {
                            send(typed);
                          }}
                          onStop={stopTyping}
                          onLeave={() => {
                            setTyping(undefined);
                          }}
                        />
                      )}
                      {(typed === undefined || ranges !== undefined) && (
                        <span aria-hidden={hidden}>{value}</span>
                      )}
                      {ranges !== undefined && (
                        <>
                          <span
                            aria-hidden={hidden}
                            className="h-4 whitespace-nowrap text-xs text-fg-muted"
                          >
                            {note}
                          </span>
                          <span id={noteId} className="sr-only">
                            {spoken}
                          </span>
                        </>
                      )}
                    </div>
                  );
                })}
              </div>
            );
          })}
        </div>
      </div>
    </>
  );
}

/** What is being typed in a cell. */
interface Typing {
  row: string; // the line's key
  column: number;
  /** The text of the number that was there: without a change there is nothing to ask. */
  before: string;
  text: string;
  wrong: boolean;
}

interface CellFieldProps {
  label: string;
  typing: Typing;
  /** The element that says what is wrong. */
  wrongId: string;
  /** The element that says the number and its range, whose line stays in sight under the field. */
  noteId?: string;
  onText: (text: string) => void;
  onSend: () => void;
  /** Gives up, and the grid takes the focus. */
  onStop: () => void;
  /** The focus went elsewhere in the page. */
  onLeave: () => void;
}

/** The field over a cell. It takes the focus as it opens: with the number selected, or after the digit that opened it. */
function CellField({
  label,
  typing,
  wrongId,
  noteId,
  onText,
  onSend,
  onStop,
  onLeave,
}: CellFieldProps) {
  const field = useRef<HTMLInputElement>(null);
  const [selected] = useState(typing.text === typing.before);
  useLayoutEffect(() => {
    field.current?.focus({ preventScroll: true });
    if (selected) field.current?.select();
  }, [selected]);
  return (
    <input
      ref={field}
      inputMode="decimal"
      autoComplete="off"
      aria-label={label}
      aria-invalid={typing.wrong || undefined}
      aria-describedby={cx(typing.wrong && wrongId, noteId) || undefined}
      className={cx(
        "absolute inset-x-0 top-0 w-full border-2 bg-surface px-3 text-right tabular-nums focus:outline-none",
        noteId === undefined ? "h-full" : "h-7",
        typing.wrong ? "border-danger" : "border-accent",
      )}
      value={typing.text}
      onChange={(event) => {
        onText(event.target.value);
      }}
      onKeyDown={(event) => {
        if (event.key === "Enter") onSend();
        else if (event.key === "Escape") onStop();
        else return;
        event.preventDefault();
        event.stopPropagation();
      }}
      onBlur={(event) => {
        // Another window took the focus, and gives it back.
        if (document.activeElement !== event.currentTarget) onLeave();
      }}
    />
  );
}
