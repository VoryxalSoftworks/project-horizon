/** What screens share about the API's answers: one page of a list, and a failure by its problem `code`. */

export interface Page<T> {
  items: T[];
  next_cursor: string | null;
}

/** An answer of the API that is not a success: its problem `code`, or `unreachable`. */
export class ApiError extends Error {
  constructor(readonly code: string) {
    super(code);
    this.name = "ApiError";
  }
}

/** The body of a call of the generated client, or an `ApiError`. */
export async function body<T>(call: Promise<{ data?: T; error?: unknown }>): Promise<T> {
  let answer: { data?: T; error?: unknown };
  try {
    answer = await call;
  } catch {
    throw new ApiError("unreachable");
  }
  if (answer.data === undefined) {
    const problem = answer.error as { code?: unknown } | undefined;
    throw new ApiError(typeof problem?.code === "string" ? problem.code : "unexpected");
  }
  return answer.data;
}
