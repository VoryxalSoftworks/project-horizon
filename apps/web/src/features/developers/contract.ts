/** What the developer portal shows of the API's contract. `apps/web/contract.ts` reads it from `api/openapi.yaml`. */
export interface Operation {
  method: string;
  path: string;
  /** In English, as the contract has it. */
  summary: string;
  permission: string;
}

export interface ApiContract {
  version: string;
  /** What an API key can be given. */
  permissions: string[];
  /** The operations that need one of those permissions. */
  operations: Operation[];
  /** The error statuses those operations declare, in order. */
  errorStatuses: string[];
}
