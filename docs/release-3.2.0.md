# 3.2.0

## Business Rules

- Platform direct purchases have the same price for the same membership rank and product. The direct inviter may receive the administrator-configured reward, including when that inviter is a distributor.
- An explicit distributor channel uses one or two authorized markup layers. Each percentage uses the buyer's net platform price, without compounding. Channel commission and platform referral rewards are mutually exclusive.
- Membership uses the buyer's fulfilled net base consumption, excluding channel markup, recharge and internal wholesale purchases. Refunds reverse the original entitlement and consumption, including commission debt where necessary.
- Existing distributors retain their status and existing price policies. They do not automatically obtain delegation rights. Administrators may grant one level of delegated distribution, constrained by product scope, cap and expiry.
- Server quotes expire after five minutes and bind the authenticated buyer, quantity, channel and rule snapshot. Replay does not charge again. Paid orders retain their contractual pricing.
- Announcements support scrolling, modal and combined modes, with versioned acknowledgement and account isolation.
- Pending benefits, reasons for zero or held rewards, durable account events and administrator reconciliation are visible in the console.

## Migration

The schema and opening journals are additive. Existing accounts, both wallet namespaces, orders, financial ledgers, credentials and pricing settings are preserved. Historical consumption with insufficient evidence is marked for review rather than invented. Existing ranks receive a 30-day transition grace period. Existing manual overrides remain unchanged until explicitly edited.

The migration seeds `commerce_v3_enabled=false`. Controlled activation sets both `commerce_v3_enabled=true` and `commerce_v3_activated=true`. Once activated, setting only the enabled flag to false pauses new trades; it does not revert to legacy pricing. Existing v3 fulfillment, benefit posting and refunds remain available.

Old orders are not repriced. Verified old pending orders add consumption once upon fulfillment. Historical disputes require an audited adjustment with an explicit reason; this version never bulk-recalculates historical commission.

## Operational Requirements

Before release: offline regression, process-termination replay, scoped authorization, browser checks, production-copy migration twice, original-table hashes and pricing shadow comparison. Preserve the production environment and use a consistent final SQLite backup during the controlled switch.

After any v3 financial transaction, do not restore a pre-release database or start the old 3.1.1 application against live new orders. Pause new trades and use a compatible forward fix. Application rollback to 3.1.1 is permitted only before activation and before new financial writes.

## Boundaries

This release keeps the existing account namespaces and does not merge customer identities. It does not introduce gift-versus-cash balance buckets, multi-level referral rewards, automatic historical compensation or an independent immutable policy-publication UI. The order snapshot is the settlement contract. Existing single-worker deployment constraints remain.

Production secrets, customer records, screenshots and private deployment evidence are intentionally excluded from Git. The private acceptance report records actual results and deployment status; this document alone is not proof of deployment.
