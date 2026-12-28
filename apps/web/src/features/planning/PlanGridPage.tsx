import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { useIntl, type IntlShape } from "react-intl";

import { useCan } from "../../auth/AuthProvider";
import { cx } from "../../design-system";
import { Failure } from "../../lib/Failure";
import { useLoad } from "../../lib/useLoad";
import { getPlan, readDemandTypes, typesOf, type Plan } from "./api";
import { CarriedCard, CarriedStatus, MadeFrom } from "./CarriedEdits";
import type { Drafts } from "./CommentForm";
import { CommentPanel, editPlace, type Commented } from "./CommentPanel";
import { useEditWords } from "./EditLines";
import { EditList } from "./EditList";
import { TotalDialog, UndoDialog } from "./EditForms";
import { cellOf, rowOf, type Cell, type Edit } from "./edits";
import { DemandReviewCard } from "./DemandReviewCard";
import { EditStatus } from "./EditStatus";
import { GridTable, type Target, type Typed } from "./GridTable";
import { LockDialog, UnlockDialog } from "./LockForms";
import { LockList } from "./LockList";
import { lockOn } from "./locks";
import { readPlan } from "./lifecycle";
import { errorMessage } from "./messages";
import { PlanHeader } from "./PlanHeader";
import { RangeSwitch } from "./RangeSwitch";
import { useCarried } from "./useCarried";
import { useCellLocks, type CellAsked } from "./useCellLocks";
import { useCommentCounts } from "./useCommentCounts";
import { useDemandReview } from "./useDemandReview";
import { AGAIN_MS, useEdits } from "./useEdits";
import { byPlace, placeOf, useLivePlan, type Place } from "./useLivePlan";
import { LiveStatus } from "./LiveStatus";
import { PeopleHere } from "./PeopleHere";
import { useGrid, type RowsPage } from "./useGrid";
import { useLocks } from "./useLocks";
import { useRanges } from "./useRanges";
import { ValueAddedCard } from "./ValueAddedCard";
import { ViewControls } from "./ViewControls";
import {
  addressOf,
  fitsAddress,
  gridKey,
  toggled,
  viewOf,
  type DemandType,
  type Levels,
  type Path,
  type View,
  type ViewSearch,
} from "./view";

export interface PlanGridPageProps {
  planId: string;
  /** The view, as the address has it. */
  search: ViewSearch;
  /** `replace`: not a step to go back to. */
  onSearch: (search: ViewSearch, replace: boolean) => void;
  /** Goes to the page of another plan. */
  onOpen: (planId: string) => void;
}

/** One plan version's numbers at any level of its hierarchies. */
export function PlanGridPage({ planId, search, onSearch, onOpen }: PlanGridPageProps) {
  const intl = useIntl();
  const [attempt, setAttempt] = useState(0);
  /** The version that was made on this page, which it then shows. */
  const [copied, setCopied] = useState<string>();
  const found = useLoad(() => getPlan(planId), JSON.stringify([planId, attempt]));
  return (
    <div className="flex flex-col gap-4">
      {found.kind !== "ready" && (
        <h1 className="text-2xl font-semibold">{intl.formatMessage({ id: "planning.title" })}</h1>
      )}
      {found.kind === "loading" && (
        <p role="status">{intl.formatMessage({ id: "common.loading" })}</p>
      )}
      {found.kind === "failed" && (
        <Failure
          message={errorMessage}
          // An id that is none cannot be a plan's.
          code={found.code === "validation_failed" ? "plan_version_not_found" : found.code}
          onRetry={() => {
            setAttempt((before) => before + 1);
          }}
        />
      )}
      {found.kind === "ready" && (
        <PlanGrid
          {...found.value}
          search={search}
          onSearch={onSearch}
          isNew={copied === planId}
          onCopied={({ id }) => {
            setCopied(id);
            onOpen(id);
          }}
          key={planId}
        />
      )}
    </div>
  );
}

/** The refusals of a request that names no demand type, or one that the plan does not have. */
const UNTYPED = new Set(["demand_type_required", "invalid_grid_query"]);

interface PlanGridProps extends Pick<PlanGridPageProps, "search" | "onSearch"> {
  plan: Plan;
  levels: Levels;
  /** The person has just made it, from another version. */
  isNew: boolean;
  onCopied: (plan: Plan) => void;
}

/** Pages read before and after an edit can take more than one time to be all of after it. */
const REFRESHES = 5;

/** The server's pace is for a page with one row open, which reads two pages of the grid and the list twice for an edit of
 * somebody else: 12 of the tenant's requests a minute. Each other open row is 5 more. */
const paceOf = (pace: number, open: number) => pace * Math.max(1, (2 + 5 * (1 + open)) / 12);

/** What a dialog is open for. */
type Asked =
  | { kind: "total"; typed: Typed; cell: Cell; seq: number; narrowed: boolean }
  | { kind: "undo"; edit: Edit; button: HTMLElement }
  | { kind: "lock"; target: Target; cell: Cell; seq: number; narrowed: boolean }
  /** `button`: of the list of locks; without it, it was asked for from the table. */
  | { kind: "unlock"; lock: Edit; button?: HTMLElement };

function PlanGrid({ plan: loaded, levels, search, onSearch, isNew, onCopied }: PlanGridProps) {
  const intl = useIntl();
  const can = useCan();
  const [plan, setPlan] = useState(loaded);
  const [types, setTypes] = useState(() => typesOf(plan));
  const view = viewOf(search, levels, types);
  const grid = useGrid(plan.id, view);
  const withRanges = view.ranges === true;
  const ranges = useRanges(plan.id, view, withRanges, grid);
  /** A plan says its demand types only once it was opened: the first answer, or a refusal, means that it was. */
  const canAskTypes =
    types === null && (grid.state === "ready" || UNTYPED.has(grid.code ?? "")) ? grid.state : "no";
  const shown = JSON.stringify(view);
  /** The view that the types could not be read at: another one asks for them again. */
  const [untypedAt, setUntypedAt] = useState<string>();
  useEffect(() => {
    if (canAskTypes === "no") return;
    let current = true;
    const settle = (found: DemandType[] | null) => {
      if (!current) return;
      setTypes(found);
      setUntypedAt(found === null ? shown : undefined);
    };
    readDemandTypes(plan.id).then(settle, () => {
      settle(null);
    });
    return () => {
      current = false;
    };
  }, [canAskTypes, plan.id, shown]);
  const asking = canAskTypes === "failed" && untypedAt !== shown;
  const demand = demandShown(intl, view, types, untypedAt === shown ? grid.demand : null);
  /** The address that a change was refused at, for being too long: the message goes with it. */
  const [refusedAt, setRefusedAt] = useState<string>();
  const here = JSON.stringify(addressOf(view, levels, types));
  // Two changes can come before the address has the first one.
  const latest = useRef(view);
  useEffect(() => {
    latest.current = view;
  });
  const show = (next: View, replace = false) => {
    const address = addressOf(next, levels, types);
    const fits = fitsAddress(address);
    setRefusedAt(fits ? undefined : here);
    if (fits) {
      latest.current = next;
      onSearch(address, replace);
    }
    return fits;
  };

  const basedOn = plan.based_on;
  const carried = useCarried(plan.id, basedOn !== null, grid.pending);
  const { carrying } = carried;
  const report = useRef<HTMLElement>(null);
  const carriedStatus = useRef<HTMLParagraphElement>(null);
  const lookAgain = () => {
    carriedStatus.current?.focus();
    carried.look();
  };
  const livePlan = useLivePlan(plan.id);
  const edits = useEdits(
    plan.id,
    { seq: grid.newest, pending: grid.pending },
    carrying,
    livePlan.now && { ...livePlan.now, pace: paceOf(livePlan.now.pace, view.open.length) },
  );
  const [inSight, setInSight] = useState<RowsPage[]>([]);
  const locks = useLocks(plan.id, view, inSight, grid.busy, edits, carrying);
  const counts = useCommentCounts(plan.id, view, inSight, grid.lines, grid.busy);
  const comments = useCommentPanel(search, onSearch);
  const [asked, setAsked] = useState<Asked>();
  /** The edits made on this page: how each one ended is said. */
  const [made, setMade] = useState<number[]>([]);
  const editWords = useEditWords(levels);
  const canEdit = plan.status === "draft" && can("consensus.edit");
  /** What was typed in the panel and not sent: closing it loses nothing. */
  const [drafts] = useState<Drafts>(() => new Map());
  const table = useRef<HTMLDivElement>(null);
  const list = useRef<HTMLElement>(null);
  const lockList = useRef<HTMLElement>(null);
  /** The cell whose locks the list shows alone, in the grid that it was chosen in. */
  const [chosen, setChosen] = useState<CellAsked & { grid: string }>();
  const gridNow = gridKey(plan.id, view);
  if (chosen !== undefined && chosen.grid !== gridNow) setChosen(undefined);
  const held = useCellLocks(plan.id, chosen, locks.list);
  /** That a cell has nothing to unlock. */
  const [said, setNotice] = useState<{
    words: string;
    /** What was known of the locks then: once that changes, it may not be so any more. */
    list: Edit[];
    pagesRead: number;
  }>();
  const isSo = said?.list === locks.list && said.pagesRead === locks.pagesRead;

  /** Numbers of before an edit that has ended, or of before and after one, are read again. */
  const newest = Math.max(edits.settled, grid.newest);
  // Not while a whole plan's edits are being applied: each of them would read every open row again.
  const behind = !carrying && grid.state === "ready" && grid.seq < newest;
  /** How often they were read for the newest edit: numbers that stay behind are not asked for without an end. */
  const refreshed = useRef({ newest: 0, times: 0 });
  const { refresh, busy, refreshCode } = grid;
  useEffect(() => {
    if (!behind || busy) return;
    if (refreshed.current.newest !== newest) refreshed.current = { newest, times: 0 };
    else if (refreshCode !== undefined || refreshed.current.times >= REFRESHES) return;
    refreshed.current.times += 1;
    refresh();
  }, [behind, busy, newest, refresh, refreshCode]);

  /** The numbers of a cell, or of a row in all the periods shown. */
  const cellsOf = ({ path, start }: Pick<Target, "path" | "start">, of: View = view) =>
    start === undefined ? rowOf(of, path, grid.periods).cell : cellOf(of, path, start);
  /** Whether the view has less of them than the plan has. */
  const isNarrowed = (target: Pick<Target, "path" | "start">) =>
    JSON.stringify(cellsOf(target)) !==
    JSON.stringify(cellsOf(target, { ...view, filters: {}, first: undefined, last: undefined }));
  const onLock = (target: Target) => {
    setNotice(undefined);
    const [cell, narrowed] = [cellsOf(target), isNarrowed(target)];
    setAsked({ kind: "lock", target, cell, seq: grid.seq, narrowed });
  };
  const onComments = (target: Target) => {
    const [cell, narrowed] = [cellsOf(target), isNarrowed(target)];
    const words = intl.formatMessage(
      { id: "planning.comment.onCell" },
      { row: target.row, period: target.period },
    );
    comments.open({ kind: "on", on: { cell }, words, narrowed });
  };
  const onUnlock = (target: Target) => {
    const { start, known, locked, whole } = target;
    const cell = cellsOf(target);
    const days =
      start === undefined
        ? rowOf(view, target.path, grid.periods)
        : { first: cell.first ?? start, last: cell.last ?? start };
    const own = view.bucket === undefined;
    const lock = lockOn(locks.list, cell, { first: days.first, last: days.last, own, whole });
    setNotice(undefined);
    setChosen(undefined);
    if (lock !== undefined) {
      setAsked({ kind: "unlock", lock });
      return;
    }
    const cellWords = { row: target.row, period: target.period };
    if (known === "known" && !locked && !locks.pending) {
      const words = intl.formatMessage({ id: "planning.unlock.free" }, cellWords);
      setNotice({ words, list: locks.list, pagesRead: locks.pagesRead });
    } else setChosen({ cell, ...cellWords, grid: gridNow });
  };

  const onMade = (edit: Edit) => {
    setMade((before) => [...before, edit.seq]);
    edits.add(edit);
    setAsked(undefined);
  };
  /** Someone moved the plan: what can be done with it changed. */
  const onMoved = () => {
    readPlan(plan.id).then(
      (seen) => {
        setPlan(seen.plan);
      },
      () => {}, // the refusal is on screen
    );
  };
  /** Somebody else submitted, published or reopened the plan, or it froze by itself. */
  const statusNow = livePlan.now?.status;
  const moved = useRef(onMoved);
  useEffect(() => {
    moved.current = onMoved;
  });
  useEffect(() => {
    if (statusNow === undefined || statusNow === plan.status) return;
    moved.current();
    const again = setInterval(() => {
      if (!document.hidden) moved.current(); // the read before failed
    }, AGAIN_MS);
    return () => {
      clearInterval(again);
    };
  }, [statusNow, plan.status]);

  /** Where the person is, for the others; an open dialog is an edit of the cell that it was opened from. */
  const [on, setOn] = useState<{ place: Place; typing: boolean }>();
  const { move } = livePlan;
  const isEditing = asked !== undefined || on?.typing === true;
  useEffect(() => {
    move(on?.place ?? null, isEditing);
  }, [move, on, isEditing]);
  const onActive = useCallback((path: Path, start: string | undefined, typing: boolean) => {
    setOn({ place: placeOf(latest.current.rows, path, start), typing });
  }, []);
  const people = useMemo(() => byPlace(livePlan.people), [livePlan.people]);

  const newestEdit = Math.max(edits.pages.items[0]?.seq ?? 0, grid.newest);
  const review = useDemandReview(plan.id, plan.status, newestEdit, onMoved);
  /** Somebody set the demand review or signed: what is on screen was read before that. */
  const reviewedAt = livePlan.now?.reviewed_at;
  const knownReview = useRef<string | null>(null);
  const { read: readReview } = review;
  useEffect(() => {
    if (reviewedAt === undefined || reviewedAt === knownReview.current) return;
    knownReview.current = reviewedAt; // also the first one: it can be of after the page read the review itself
    readReview().catch(() => {}); // the card says why
  }, [reviewedAt, readReview]);
  /** Whether every number on screen includes the plan's newest edit: only then they can be signed off. */
  const isCurrent =
    grid.state === "ready" &&
    grid.lines.length > 0 &&
    grid.periods.length > 0 &&
    !(grid.busy || grid.pending || edits.pending || carrying) &&
    grid.seq === newestEdit;
  const form = {
    planId: plan.id,
    levels,
    onMade,
    onMoved,
    onClose: () => {
      setAsked(undefined);
      edits.look(); // an edit whose answer was lost is there
    },
  };
  return (
    <div className={cx("flex flex-col gap-4", comments.panel !== undefined && "md:pr-96")}>
      <PlanHeader
        plan={plan}
        isDirect={review.found === null && review.code === undefined}
        onReview={() => {
          review.read().catch(() => {}); // the card says why
        }}
        onPlan={setPlan}
        onCopied={onCopied}
      />
      <DemandReviewCard
        plan={plan}
        read={review}
        seq={isCurrent ? grid.seq : undefined}
        narrowed={
          view.first !== undefined ||
          view.last !== undefined ||
          Object.keys(view.filters).length > 0
        }
        onStale={edits.look}
        onMoved={onMoved}
      />
      <ValueAddedCard
        plan={plan}
        levels={levels}
        types={types}
        typesAwaited={types === null && untypedAt !== shown && (grid.state !== "failed" || asking)}
        type={types === null ? (view.type ?? grid.demand ?? undefined) : view.type}
      />
      {basedOn !== null && <MadeFrom plan={plan} basedOn={basedOn} takesFocus={isNew} />}
      {basedOn !== null && (
        <CarriedStatus
          ref={carriedStatus}
          carried={carried}
          onLook={lookAgain}
          onShow={() => report.current?.focus()}
        />
      )}
      <p className="text-sm text-fg-muted">
        {canEdit &&
          `${intl.formatMessage({ id: "planning.edit.hint" })} ${intl.formatMessage({ id: "planning.lock.hint" })} `}
        {intl.formatMessage({ id: "planning.comment.hint" })}
      </p>
      <ViewControls
        planId={plan.id}
        levels={levels}
        types={types ?? []}
        view={view}
        onView={show}
      />
      {demand !== undefined && <p className="text-sm">{demand}</p>}
      <RangeSwitch
        on={withRanges}
        onChange={(on) => {
          show({ ...latest.current, ranges: on || undefined }, true);
        }}
        ranges={ranges}
        periods={grid.periods.length}
      />
      <PeopleHere people={livePlan.people} count={livePlan.count} />
      <LiveStatus edits={edits.pages.items} seq={grid.state === "ready" ? grid.seq : undefined} />
      <EditStatus edits={edits} made={made} grid={grid} behind={behind} carrying={carrying} />
      <p role="status" className="text-sm font-medium empty:sr-only">
        {isSo && said.words}
      </p>
      {locks.code !== undefined && (
        <Failure
          code={locks.code}
          message={(one) =>
            one === "unauthenticated" ? errorMessage(one) : "planning.lock.unread"
          }
          onRetry={locks.retry}
        />
      )}
      {counts.code !== undefined && (
        <Failure
          code={counts.code}
          message={(one) =>
            one === "unauthenticated" ? errorMessage(one) : "planning.comment.unread"
          }
          onRetry={counts.retry}
        />
      )}
      {refusedAt === here && <p role="alert">{intl.formatMessage({ id: "planning.view.full" })}</p>}
      {(grid.state === "loading" || grid.state === "preparing" || asking) && (
        <p role="status">
          {intl.formatMessage({
            id: grid.state === "preparing" ? "planning.preparing" : "common.loading",
          })}
        </p>
      )}
      {grid.state === "failed" && !asking && (
        <Failure
          message={errorMessage}
          code={grid.code ?? "unexpected"}
          onRetry={() => {
            setUntypedAt(undefined);
            grid.read([]);
          }}
        />
      )}
      {grid.state === "ready" &&
        (grid.lines.length === 0 || grid.periods.length === 0 ? (
          <p role="status">
            {intl.formatMessage({
              id: grid.periods.length === 0 ? "planning.noPeriods" : "planning.empty",
            })}
          </p>
        ) : (
          <GridTable
            ref={table}
            label={intl.formatMessage({ id: "planning.table" }, { name: plan.name })}
            lines={grid.lines}
            periods={grid.periods}
            bucket={view.bucket}
            levels={view.rows}
            ranges={withRanges && ranges.unavailable === null ? ranges : undefined}
            locks={locks}
            comments={counts}
            people={people}
            onActive={onActive}
            onShown={setInSight}
            onToggle={(path) => {
              show(toggled(latest.current, path), true);
            }}
            onRead={grid.read}
            onType={
              canEdit
                ? (typed) => {
                    const cell = cellOf(view, typed.path, typed.start);
                    const narrowed = isNarrowed(typed);
                    setAsked({ kind: "total", typed, cell, seq: grid.seq, narrowed });
                  }
                : undefined
            }
            onLock={canEdit ? onLock : undefined}
            onUnlock={canEdit ? onUnlock : undefined}
            onComments={onComments}
          />
        ))}
      {basedOn !== null && (
        <CarriedCard
          ref={report}
          carried={carried}
          onLook={lookAgain}
          edits={edits.pages.items}
          levels={levels}
        />
      )}
      {(locks.list.length > 0 || chosen !== undefined) && (
        <LockList
          ref={lockList}
          locks={locks.list}
          levels={levels}
          of={chosen}
          held={held}
          onAll={() => {
            setChosen(undefined);
          }}
          onUnlock={
            canEdit
              ? (lock, button) => {
                  setAsked({ kind: "unlock", lock, button });
                }
              : undefined
          }
          onGone={() => table.current?.focus({ preventScroll: true })}
        />
      )}
      <EditList
        ref={list}
        edits={edits}
        levels={levels}
        onUndo={
          canEdit
            ? (edit, button) => {
                setAsked({ kind: "undo", edit, button });
              }
            : undefined
        }
        onComments={(edit, button) => {
          const words = editPlace(intl.formatMessage, editWords, edit);
          const on = { adjustment_id: edit.id };
          comments.open({ kind: "on", on, words, narrowed: false }, button);
        }}
      />
      {asked?.kind === "total" && (
        <TotalDialog
          {...form}
          typed={asked.typed}
          cell={asked.cell}
          seq={asked.seq}
          narrowed={asked.narrowed}
          settled={edits.settled}
          newest={Math.max(newestEdit, livePlan.now?.seq ?? 0)}
          demand={demand}
          stopped={carrying ? carried.stopped : edits.stopped}
          onLook={carrying ? carried.look : edits.look}
          onSeen={(seq) => {
            if (seq > (edits.pages.items[0]?.seq ?? 0)) edits.look();
          }}
          onReturnFocus={() => table.current?.focus({ preventScroll: true })}
        />
      )}
      {asked?.kind === "lock" && (
        <LockDialog
          {...form}
          target={asked.target}
          cell={asked.cell}
          seq={asked.seq}
          narrowed={asked.narrowed}
          settled={edits.settled}
          newest={Math.max(newestEdit, livePlan.now?.seq ?? 0)}
          demand={demand}
          stopped={carrying ? carried.stopped : edits.stopped}
          onLook={carrying ? carried.look : edits.look}
          onReturnFocus={() => table.current?.focus({ preventScroll: true })}
        />
      )}
      {asked?.kind === "unlock" && (
        <UnlockDialog
          {...form}
          lock={asked.lock}
          onReturnFocus={() => {
            if (asked.button === undefined) table.current?.focus({ preventScroll: true });
            else
              (asked.button.isConnected
                ? asked.button
                : (lockList.current ?? table.current)
              )?.focus();
          }}
        />
      )}
      {asked?.kind === "undo" && (
        <UndoDialog
          {...form}
          edit={asked.edit}
          onReturnFocus={() => {
            (asked.button.isConnected ? asked.button : list.current)?.focus();
          }}
        />
      )}
      {comments.panel !== undefined && (
        <CommentPanel
          key={comments.panel.opened}
          about={comments.panel.about}
          planId={plan.id}
          levels={levels}
          edits={edits.pages.items}
          drafts={drafts}
          canWrite={can("comments.write")}
          onChanged={(on) => {
            if ("cell" in on) counts.again();
          }}
          onClose={comments.close}
          onReturnFocus={() => {
            if (comments.isOpen.current) return;
            const { button } = comments.panel ?? {};
            if (button === undefined) table.current?.focus({ preventScroll: true });
            else (button.isConnected ? button : list.current)?.focus();
          }}
        />
      )}
    </div>
  );
}

interface OpenPanel {
  about: Commented;
  /** Goes up with each opening: another panel, also for the same thing. */
  opened: number;
  /** The button that opened it; without one, the table takes the focus back. */
  button?: HTMLElement;
}

/** What the panel of the comments is open for: what a person chose here, or the comment of the address, which leaves
 * the address once another is chosen or the panel closes. */
function useCommentPanel(search: ViewSearch, onSearch: PlanGridPageProps["onSearch"]) {
  const asked = search.comment;
  const [seen, setSeen] = useState(asked);
  const [panel, setPanel] = useState<OpenPanel | undefined>(
    asked === undefined ? undefined : { about: { kind: "comment", id: asked }, opened: 0 },
  );
  const isOpen = useRef(false);
  useEffect(() => {
    isOpen.current = panel !== undefined;
  }, [panel]);
  const show = (about: Commented, button?: HTMLElement) => {
    setPanel((before) => ({ about, opened: (before?.opened ?? 0) + 1, button }));
  };
  if (asked !== seen) {
    setSeen(asked);
    if (asked !== undefined) show({ kind: "comment", id: asked }); // of another notice
  }
  const forget = () => {
    if (asked !== undefined) onSearch({ ...search, comment: undefined }, true);
  };
  return {
    panel,
    /** A panel that closed for another one leaves the focus to it. */
    isOpen,
    open: (about: Commented, button?: HTMLElement) => {
      show(about, button);
      forget();
    },
    close: () => {
      setPanel(undefined);
      forget();
    },
  };
}

/** Which demand the numbers are of, in words, for a plan of several kinds. `answered`: what the API says of its numbers
 * when the plan's own list could not be read. */
function demandShown(
  intl: IntlShape,
  view: View,
  types: DemandType[] | null,
  answered: DemandType | null,
): string | undefined {
  const type = types === null ? answered : view.type;
  if (type === null || type === undefined) return undefined;
  return intl.formatMessage(
    { id: types === null ? "planning.demand.alone" : "planning.demand.shown" },
    { type: intl.formatMessage({ id: `data.value.${type}` }) },
  );
}
