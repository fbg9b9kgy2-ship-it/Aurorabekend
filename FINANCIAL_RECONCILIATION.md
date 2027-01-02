# Financial reconciliation — QA / dry run only

Base: production release/main-bot-connection (3fb12ead). No setting changes, deployment, live Telegram payments, refunds or payouts.

Owner-only GET /api/admin/payment-reconciliation?kind=ledger is a repeatable-read, read-only projection of marketplace order and immutable split records. All *_cents values are hundredths of XTR, not cash or a platform-verified balance. It lists gross active/refunded orders, separate retained and reversed reserves, split/receipt anomalies and undeliverable paid order counts. Exception totals include XTR only; non-XTR exceptions are counted separately. No payout authorization; withdrawable_cents is always zero.

Operator: reconcile against Telegram receipts independently before deciding any monetary action in a separate authorized process. Never interpret this projection as a transferable balance. A signed receipt for a rejected listing after checkout is persisted as an unavailable_market_delivery exception rather than fulfilled; replay remains idempotent and the original checkout is preserved for manual review. Incoming matching refund notifications can close exceptions, but the app never initiates a refund. Historical paid orders blocked after later moderation remain visible as unavailable paid orders; do not silently divert or release their reserve.

Synthetic CI: replay signed receipts and refund notifications, check single immutable split, exact reserve accounting and no refund/payout API calls. Real payments remain disabled until independent operational verification and approval.
