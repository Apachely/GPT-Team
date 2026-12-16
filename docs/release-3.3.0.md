# 3.3.0

Release date: 2026-09-19. Based on the published 3.2.0 main branch.

## Revision 1

The original v3.3.0 tag is preserved. Use v3.3.0-r1 for deployment.
Production verification found that the legacy startup parent backfill could
restore relationships deliberately detached by the platform migration.
Revision 1 honors the explicit migration marker and includes a regression
covering platform migration, retirement, and two subsequent full startups.
Audited relationship corrections preserve historical referral and wallet rows.

## Changes

- Platform-controlled distributor grants; existing eligible distributors retain
  their grants and become platform-direct. Delegated grants are retired.
- Platform retail pricing, administrator-controlled pickup discounts, direct
  referral rewards, and qualified consumption based on successful fulfillment.
- Internal-use wallet balances, administrator adjustment audit records, and
  clearer member/order/card navigation.
- Per-Team invitation serialization with concurrency across different Teams.
  Failed seat allocation releases the eligible card reservation; confirmed
  deliveries must never be reset.
- Clearer task history and audit records; improved Team identity/snapshot handling.
- Configurable public maintenance page and animated red status interface;
  scrolling and modal announcements.
- Retired online-update endpoints and executor stay removed.
- Synchronize email-code activation with the ORM session to prevent a retained
  insertion object from rejecting a correctly delivered verification code.

## Upgrade

Use the existing production data and environment mounts. Do not import an old
database, regenerate encryption keys, or replay historical financial events.
Verify the release manifest and dependency lock before switching containers.

Apply schema migrations with production writers stopped. The explicit migration
`scripts/migrate_platform_distribution.py` defaults to dry-run and uses an
idempotency marker. Its authorized apply step converts the existing grant tree
to platform-direct grants and sets the global direct-referral rate to 500 basis
points (5%). Per-product configured referral overrides remain explicit.

Account retirement uses `scripts/retire_member_to_platform.py` with an exact
member number and active platform administrator ID. It disables access and
preserves financial history; it never physically deletes the account.

Historical clawbacks, commission compensation, or ambiguous invitation recovery
are separate audited data operations, not implicit effects of installing this
release. Validate each source event before writing an adjustment.

After startup check readiness, authentication boundaries, version/hash
consistency, database integrity, referral configuration, and scheduler logs.
Never restore an old financial database as an application rollback.
