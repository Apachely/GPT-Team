# Seat availability consistency — 2026-09-11

Admin workspace rows previously advertised old free seats for workspaces excluded from public redemption because their credentials or status were invalid. A local premium limit of zero could also hide otherwise available provider seats, while the occupied/paid ratio did not explain the restriction.

Admin availability now uses the same workspace eligibility check as public totals, retains historical capacity, and distinguishes expired subscriptions, unavailable workspaces, disabled premium seats and manual limits. The table displays explicit redeemable counts. Editing unrelated fields no longer resubmits seat capacity settings. Product stock uses the shared sellable buckets, preserving reserved seats.

The release was based on the current running image. Only changed files and newly built console assets were overlaid. A separate pre-existing host-source edit in `team.py` was retained through a contextual patch; no existing code was reset. The workspace 2 limit was changed to official mode by a concurrent admin action before this deployment, and was left intact.

Validation: 86 backend tests and 17 frontend seat-display tests passed, with TypeScript and production frontend build passing. The previous disabled-pool label assertion was updated from “full” to “not enabled”. Tests used isolated databases with no production data mount.

At 2026-09-11 20:46:47 Beijing time, a read-only SQLite transaction verified that both admin and public reported standard 0 and premium 3 redeemable seats, with one available workspace. Workspace 16 retained its old capacity but correctly reported zero redeemable seats because credential refresh had failed. Inventory can change after this snapshot through normal redemptions and releases.

All 56 database tables were byte-value identical across the code switch. SQLite integrity and foreign-key checks passed. No data migration or business-row edit was performed. Backup directory on the server: `/opt/team-manage-refresh-json-ui/data/backups/codex-seat-consistency-20260911`. Release image: `team-manage-refresh:seat-consistency-20260911`.
