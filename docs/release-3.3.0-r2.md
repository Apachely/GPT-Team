# 3.3.0-r2

Release date: 2026-09-19. Revision of the published 3.3.0-r1 line.

## Fixed

- Manual administrator closure of a Team's redemption remains closed after
  successful upstream synchronization. The target Team can only be reopened
  explicitly by an administrator.
- Standard-seat sales now support an independent local administrator limit.
  The configured limit is bounded by the official provider capacity and is
  preserved across synchronization.
- Standard and premium seat display, public redemption eligibility, order
  reservation, and atomic inventory decrement now use the same eligibility
  rules. Closed, invalid, expired, and locally exhausted Teams are excluded
  consistently.
- A manually marked abnormal Team is no longer silently re-enabled by a
  later synchronization result.
- Console build artifacts and the release manifest were refreshed together.

## Verification

- 218 focused backend tests passed across seat display, inventory, redemption,
  queue, migration, and safety coverage.
- 151 frontend tests passed.
- Vue type checking and the production frontend build passed.
- `git diff --check` passed.

The full repository regression suite was started but intentionally stopped
after confirming it was progressing too slowly for this release window. It is
not represented as a full-suite pass.

## Deployment

Use the existing production database and environment mounts. The deployment
replaces the application container with `team-manage-refresh:3.3.0-r2`,
applies the idempotent schema migration, and verifies `/ready`. It does not
recreate keys, import an old database, or reboot the host.
