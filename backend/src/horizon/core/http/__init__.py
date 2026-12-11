"""The HTTP conventions every endpoint follows (09-api-design §3), applied in one place.

- `problems`: errors as `application/problem+json` with stable codes (§3.3).
- `pagination`: cursor pages for every list (§3.1).
- `idempotency`: `Idempotency-Key` on POST endpoints that create resources or start jobs (§3.4).
- `rate_limits`: per-user and per-tenant token buckets in Valkey (§3.7).
- `identity`: who calls, from the auth layer (#11).
- `conventions`: what a route must declare; tests fail a route that does not.
"""
