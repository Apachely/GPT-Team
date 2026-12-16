# 3.3.0-r3

Release date: 2026-09-19. Routing and inventory correction on the published
3.3.0-r2 line.

## Fixed

- Automatic redemption now considers both `active` and stale `full` Teams,
  then filters by the actual official standard or premium seat inventory,
  redemption switch, identity state, expiry, warranty route, and local
  administrator limit.
- A Team marked `full` locally is no longer excluded when the latest official
  snapshot still reports a redeemable standard seat.
- Standard-seat reservation reconciles a complete official snapshot before its
  atomic local reservation, preventing stale local counters from producing a
  false “seat shortage”.
- Order seat reservation and public/admin seat totals use the same inventory
  gate as foreground redemption.
- Busy Teams stay out of the queue dispatch fallback; queued work waits for a
  different eligible Team instead of repeatedly hitting one unavailable
  provider.
- Directly selected queued Teams now use the same eligibility validation as
  automatic routing.
- 429 responses release the provisional seat and card claim, mark the provider
  Team as abnormal, stop new automatic dispatch, and expose a structured
  retryable reason in task history.
- Task history and card views retain the resolved Team and stable diagnostic
  fields.

## Verification

- Focused seat-display and warranty routing tests passed: `19 passed,
  6 subtests passed`.
- Focused compatibility tests passed: `14 passed`.
- Targeted routing compatibility tests passed: `3 passed`.
- Python compilation and `git diff --check` passed.
- The full repository suite was not run, per the scoped local-test request.

## Deployment

Use the existing production database and environment mounts. Keep the existing
encryption and session keys. Build and switch to
`team-manage-refresh:3.3.0-r3`, apply only idempotent startup migrations, and
verify `/ready` plus the seat-routing diagnostics. Do not import an old
database or rewrite production history.
