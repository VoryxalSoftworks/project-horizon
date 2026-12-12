# @horizon/api-client-ts

The typed client of the Horizon API. `src/schema.ts` is generated from [api/openapi.yaml](../../api/openapi.yaml): don't edit it.

After changing an endpoint, run `make openapi` from the repo root. Without make:

```bash
uv run --project backend python -m horizon.entrypoints.openapi
pnpm --filter @horizon/api-client-ts run generate
```

```ts
import { createApiClient } from "@horizon/api-client-ts";

const api = createApiClient({ baseUrl: "/api" });
const { data } = await api.GET("/version");
```
