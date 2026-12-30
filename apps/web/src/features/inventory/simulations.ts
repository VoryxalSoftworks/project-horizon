/** The calls of the policy simulations, and what their screens are of. */
import type { components } from "@horizon/api-client-ts";
import { ApiError, body, type Page } from "@horizon/web-kit/lib";

import { api } from "../../api/client";
import type { Run } from "./api";

type Schemas = components["schemas"];
export type Simulation = Schemas["SimulationOut"];
export type SimulationSummary = Schemas["SimulationSummaryOut"];
export type SimulationRequest = Schemas["SimulationIn"];
export type SimulationScope = Schemas["SimulationScope"];
export type SimulatedPolicy = Schemas["SimulatedPolicy"];
export type SimulationGroup = Schemas["SimulationGroup"];
export type PolicyResult = Schemas["PolicyResultOut"];
export type Segment = NonNullable<SimulationGroup["segment"]>;

export const SEGMENTS = Object.keys({
  AX: 0,
  AY: 0,
  AZ: 0,
  BX: 0,
  BY: 0,
  BZ: 0,
  CX: 0,
  CY: 0,
  CZ: 0,
} satisfies Record<Segment, 0>) as Segment[];

const PAGE = 50;
const RUNS = 100; // the newest ones that the form offers

export function listSimulations(cursor?: string): Promise<Page<SimulationSummary>> {
  return body(api.GET("/v1/policy-simulations", { params: { query: { limit: PAGE, cursor } } }));
}

export function getSimulation(id: string): Promise<Simulation> {
  return body(
    api.GET("/v1/policy-simulations/{simulation_id}", { params: { path: { simulation_id: id } } }),
  );
}

/** Sent again with the same key, it makes one simulation, and starts it if it had not started. */
export async function askSimulation(request: SimulationRequest, key: string): Promise<string> {
  const params = { header: { "Idempotency-Key": key } };
  const call = api.POST("/v1/policy-simulations", { params, body: request });
  return (await body<Simulation>(call)).id;
}

export function getRun(id: string): Promise<Run> {
  return body(api.GET("/v1/forecast-runs/{run_id}", { params: { path: { run_id: id } } }));
}

/** What the form starts from. */
export interface Start {
  /** The completed runs to choose from, the newest first. */
  runs: Run[];
  /** The earlier simulation that fills it in. */
  from?: Simulation;
  /** The run that was asked for, if it can still be simulated. */
  runId?: string;
  /** It cannot: it was deleted, or did not complete. */
  runGone: boolean;
}

/** What `read` gives, or nothing for what the API does not have. */
async function unlessGone<T>(read: Promise<T>): Promise<T | undefined> {
  try {
    return await read;
  } catch (error) {
    const gone = ["run_not_found", "simulation_not_found", "validation_failed"];
    if (error instanceof ApiError && gone.includes(error.code)) return undefined;
    throw error;
  }
}

/** The runs, with the one of the address or of the earlier simulation also when it is not among the newest. */
export async function readStart(run?: string, from?: string): Promise<Start> {
  const query = { status: "completed", limit: RUNS } as const;
  const [{ items }, earlier] = await Promise.all([
    body(api.GET("/v1/forecast-runs", { params: { query } })),
    from === undefined ? undefined : unlessGone(getSimulation(from)),
  ]);
  const wanted = run ?? earlier?.run_id;
  const start = { runs: items, from: earlier, runId: wanted, runGone: false };
  if (wanted === undefined || items.some(({ id }) => id === wanted)) return start;
  const found = await unlessGone(getRun(wanted));
  return found?.status === "completed"
    ? { ...start, runs: [...items, found] }
    : { ...start, runId: undefined, runGone: true };
}
