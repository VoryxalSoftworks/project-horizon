/** What the form of a simulation says, what is wrong with it, and the request that it makes. */
import {
  SEGMENTS,
  type Segment,
  type SimulatedPolicy,
  type Simulation,
  type SimulationRequest,
} from "./simulations";

export const MOST_POLICIES = 3; // besides the current one, as the API takes them
const LONGEST_NAME = 60;
const MOST_DAYS = 3650;

/** The days that a policy may change, by the name that the API gives them. */
export const DAYS = ["lead_time_days", "lead_time_deviation_days", "review_days"] as const;
export type DaysField = (typeof DAYS)[number];

/** A policy as it is typed. An empty field stays as the run has it. */
export interface PolicyDraft {
  key: number;
  name: string;
  days: Record<DaysField, string>;
  /** In percent. */
  levels: Partial<Record<Segment, string>>;
}

export interface Draft {
  runId: string;
  segments: Segment[];
  location: string;
  item: string;
  policies: PolicyDraft[];
}

export type Problem =
  | "runMissing"
  | "nameMissing"
  | "nameLong"
  | "nameCurrent"
  | "nameTaken"
  | "days"
  | "level"
  | "nothing";

/** What is wrong, by field: `run`, or `fieldOf` a policy. */
export type Problems = Readonly<Record<string, Problem | undefined>>;

export const fieldOf = (policy: PolicyDraft, field: "name" | DaysField | Segment) =>
  `${String(policy.key)}.${field}`;

export function emptyPolicy(key: number): PolicyDraft {
  const days = { lead_time_days: "", lead_time_deviation_days: "", review_days: "" };
  return { key, name: "", days, levels: {} };
}

/** The segments of the scope: all of them while none is ticked. */
export const segmentsOf = ({ segments }: Pick<Draft, "segments">): readonly Segment[] =>
  segments.length === 0 ? SEGMENTS : SEGMENTS.filter((one) => segments.includes(one));

/** An earlier simulation, to change and ask for again. `write`: a number as the person would type it. */
export function draftOf(
  runId: string,
  from: Simulation | undefined,
  write: (value: number) => string,
): Draft {
  if (from === undefined)
    return { runId, segments: [], location: "", item: "", policies: [emptyPolicy(0)] };
  const text = (value: number | null | undefined) => (value == null ? "" : write(value));
  return {
    runId,
    segments: from.scope.segments ?? [],
    location: from.scope.location_code ?? "",
    item: from.scope.item_code ?? "",
    policies: from.policies.map((policy, key) => ({
      key,
      name: policy.name,
      days: {
        lead_time_days: text(policy.lead_time_days),
        lead_time_deviation_days: text(policy.lead_time_deviation_days),
        review_days: text(policy.review_days),
      },
      levels: Object.fromEntries(
        Object.entries(policy.service_levels ?? {}).map(([name, level]) => [
          name,
          write(tidy(level * 100)),
        ]),
      ),
    })),
  };
}

/** Without what the division by 100 adds: 0.999, and not 0.9990000000000001. */
const tidy = (value: number) => Number(value.toPrecision(12));

/** The request, or what is wrong with the form. `read`: the number in a text; `current`: what the screen calls the
 * policy that is compared with. */
export function requestOf(
  draft: Draft,
  read: (text: string) => number | undefined,
  current: string,
): { request: SimulationRequest } | { problems: Problems } {
  const problems: Record<string, Problem> = {};
  if (draft.runId === "") problems.run = "runMissing";
  const reserved = ["current", current.toLowerCase()];
  const names = new Set<string>();
  const policies = draft.policies.map((policy) => {
    const name = policy.name.trim();
    const wrong = nameProblem(name, names, reserved);
    if (wrong !== undefined) problems[fieldOf(policy, "name")] = wrong;
    names.add(name);

    const made: SimulatedPolicy = { name };
    let changes = false;
    for (const field of DAYS) {
      const text = policy.days[field].trim();
      if (text === "") continue;
      changes = true;
      const days = read(text);
      if (days === undefined || days > MOST_DAYS) problems[fieldOf(policy, field)] = "days";
      else made[field] = days;
    }
    const levels: Partial<Record<Segment, number>> = {};
    for (const segment of segmentsOf(draft)) {
      const text = (policy.levels[segment] ?? "").trim();
      if (text === "") continue;
      changes = true;
      const level = tidy((read(text) ?? 0) / 100);
      if (level <= 0 || level >= 1) problems[fieldOf(policy, segment)] = "level";
      else levels[segment] = level;
    }
    if (Object.keys(levels).length > 0) made.service_levels = levels;
    if (!changes) problems[fieldOf(policy, "lead_time_days")] = "nothing";
    return made;
  });
  if (Object.keys(problems).length > 0) return { problems };
  const [location, item] = [draft.location.trim(), draft.item.trim()];
  return {
    request: {
      run_id: draft.runId,
      policies,
      scope: {
        ...(draft.segments.length > 0 && { segments: [...segmentsOf(draft)] }),
        ...(location !== "" && { location_code: location }),
        ...(item !== "" && { item_code: item }),
      },
    },
  };
}

function nameProblem(
  name: string,
  taken: ReadonlySet<string>,
  reserved: readonly string[],
): Problem | undefined {
  if (name === "") return "nameMissing";
  if (Array.from(name).length > LONGEST_NAME) return "nameLong";
  if (reserved.includes(name.toLowerCase())) return "nameCurrent";
  return taken.has(name) ? "nameTaken" : undefined;
}
